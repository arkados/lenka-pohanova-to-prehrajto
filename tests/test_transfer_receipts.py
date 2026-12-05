from types import SimpleNamespace
import copy
from dataclasses import replace
from io import BytesIO
import json
from threading import Event
import pytest
import requests

from lenka_sync.series.models import Episode
from lenka_sync import transfer
from lenka_sync.state import VariantState
from lenka_sync.media.models import Candidate
from lenka_sync.series.resilience import TargetPending


def setup_transfer(monkeypatch):
    monkeypatch.setattr(transfer, "rename_video", lambda *_: None)
    monkeypatch.setattr(transfer.EpisodeSourceProvider, "authenticated", lambda *_: SimpleNamespace(session=object()))
    monkeypatch.setattr(transfer, "owned_name", lambda *_: "The Big Bang Theory S01E01 Pilot CZ Dabing")
    monkeypatch.setattr(transfer, "prepare_source", lambda _, candidate, __: candidate)
    monkeypatch.setattr(transfer, "target_confirmed", lambda *_: True)


def run(row, state, *, target_login=lambda: object(), transient_pause=None):
    return transfer.upload_continuously(
        row if isinstance(row, list) else [row],
        state,
        workers=1,
        source_email="source",
        source_password="test",
        target_email="target@example.invalid",
        target_password="test",
        target_login=target_login,
        require_original_size=True,
        select_source=lambda value: value,
        recover_source_errors=True,
        recover_target_errors=True,
        transient_pause=transient_pause,
    )


def test_allocated_target_without_receipt_is_never_uploaded_twice(tmp_path, czech_row, monkeypatch):
    setup_transfer(monkeypatch)
    czech_row["display_name"] = "The Big Bang Theory S01E01 Pilot CZ Dabing"
    state = VariantState(tmp_path / "uploads.json", "cz")
    calls = []

    def relay(_, __, candidate, *args, **kwargs):
        calls.append(candidate.source_id)
        kwargs["on_prepared"]("777", candidate.size_bytes)
        return SimpleNamespace(video_id="777")

    monkeypatch.setattr(transfer.prehrajto, "relay_upload", relay)
    run(czech_row, state)
    record = state.row(Episode.from_dict(czech_row["episode"]))
    assert record["prepared_target"]["target_video_id"] == "777"
    assert not record.get("upload")
    # Simulate a due retry after restart; the saved ID must still block another POST.
    record["attempts"] = []
    run(czech_row, state)
    assert calls == ["123"]
    assert not record.get("upload")


def test_confirmed_upload_requires_exact_bytes_and_http_receipt(tmp_path, czech_row, monkeypatch):
    setup_transfer(monkeypatch)
    czech_row["display_name"] = "The Big Bang Theory S01E01 Pilot CZ Dabing"
    state = VariantState(tmp_path / "uploads.json", "cz")
    monkeypatch.setattr("lenka_sync.series.resilience.requests.post", lambda *_, **__: SimpleNamespace(status_code=201))

    def relay(_, __, candidate, *args, **kwargs):
        kwargs["on_prepared"]("777", candidate.size_bytes)
        reader = SimpleNamespace(position=candidate.size_bytes, total=candidate.size_bytes)
        encoder = SimpleNamespace(fields=[("files", ("episode.mkv", reader, "video/mp4"))])
        kwargs["upload_requester"]("https://upload.invalid", data=encoder)
        return SimpleNamespace(video_id="777")

    monkeypatch.setattr(transfer.prehrajto, "relay_upload", relay)
    assert run(czech_row, state)["uploaded_or_reconciled"] == 1
    record = state.row(Episode.from_dict(czech_row["episode"]))
    assert record["upload"]["target_video_id"] == "777"
    assert "prepared_target" not in record


def test_current_gateway_keeps_receipt_and_request_completion_guards(tmp_path, czech_row, monkeypatch):
    state = VariantState(tmp_path / "uploads.json", "cz")
    episode = Episode.from_dict(czech_row["episode"])
    state.row(episode)["prepared_target"] = dict(target_video_id="777", size_bytes=500_000_000)
    request = transfer.receipt_requester(state, episode)
    reader = SimpleNamespace(position=1, total=500_000_000)
    encoder = SimpleNamespace(fields=[("files", ("episode.mkv", reader, "video/mp4"))])
    destinations = []
    sdk_destination = transfer.prehrajto.UPLOAD_URL

    def post(url, **kwargs):
        assert not request.finished.is_set()
        assert kwargs["timeout"] == (300, 300)
        destinations.append(url)
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr("lenka_sync.series.resilience.requests.post", post)
    request(sdk_destination, data=encoder)
    assert request.finished.is_set()
    assert not state.row(episode).get("transfer_receipt")
    assert state.row(episode)["transfer_failure"]["source_bytes_read"] == 1
    reader.position = reader.total
    request(sdk_destination, data=encoder)
    assert request.finished.is_set()
    assert destinations == ["https://upload.premiumcdn.net/upload/"] * 2
    assert transfer.prehrajto.UPLOAD_URL == sdk_destination
    assert state.row(episode)["transfer_receipt"]["source_bytes_read"] == 500_000_000


def test_failed_request_keeps_partial_byte_evidence_without_secret_messages(tmp_path, czech_row, monkeypatch):
    state = VariantState(tmp_path / "uploads.json", "cz")
    episode = Episode.from_dict(czech_row["episode"])
    state.row(episode)["prepared_target"] = dict(target_video_id="777", size_bytes=500_000_000)
    request = transfer.receipt_requester(state, episode)
    reader = SimpleNamespace(position=6_000_000, total=500_000_000)
    encoder = SimpleNamespace(fields=[("files", ("episode.mkv", reader, "video/mp4"))])

    def post(*args, **kwargs):
        try:
            raise TimeoutError("private-signed-token")
        except TimeoutError as error:
            raise transfer.requests.ConnectionError("private-password") from error

    monkeypatch.setattr("lenka_sync.series.resilience.requests.post", post)
    with pytest.raises(transfer.requests.ConnectionError):
        request(transfer.prehrajto.UPLOAD_URL, data=encoder)
    assert request.finished.is_set()
    record = state.row(episode)
    assert not record.get("transfer_receipt")
    assert record["prepared_target"]["target_video_id"] == "777"
    evidence = record["transfer_failure"]
    assert evidence["source_bytes_read"] == 6_000_000
    assert [e["type"] for e in evidence["errors"]] == ["ConnectionError", "TimeoutError"]
    assert "private-" not in json.dumps(evidence)


@pytest.mark.parametrize("payload", [
    {"files": [{"error": "private-signed-token"}]},
    {"success": False, "message": "private-password"},
])
def test_http_200_error_payload_cannot_create_a_complete_transfer_receipt(tmp_path, czech_row, monkeypatch, payload):
    state = VariantState(tmp_path / "uploads.json", "cz")
    episode = Episode.from_dict(czech_row["episode"])
    state.row(episode)["prepared_target"] = dict(target_video_id="777", size_bytes=500_000_000)
    reader = SimpleNamespace(position=500_000_000, total=500_000_000)
    encoder = SimpleNamespace(fields=[("files", ("episode.mkv", reader, "video/mp4"))])
    response = SimpleNamespace(status_code=200, headers={"Content-Type": "application/json"}, json=lambda: payload)
    monkeypatch.setattr(transfer.requests, "post", lambda *_, **__: response)
    request = transfer.receipt_requester(state, episode)
    with pytest.raises(transfer.requests.HTTPError):
        request(transfer.prehrajto.UPLOAD_URL, data=encoder)
    assert request.finished.is_set()
    record = state.row(episode)
    assert not record.get("transfer_receipt") and not record.get("transfer_statistics")
    assert record["prepared_target"]["target_video_id"] == "777"
    assert "private-" not in json.dumps(record)


def accepted(state, row, video_id, name):
    episode = Episode.from_dict(row["episode"])
    candidate = Candidate.from_dict(row["selected"])
    state.prepared(episode, candidate, name)
    record = state.row(episode)
    record["prepared_target"] = dict(target_video_id=video_id, size_bytes=candidate.size_bytes)
    record["transfer_receipt"] = dict(
        target_video_id=video_id, size_bytes=candidate.size_bytes, source_bytes_read=candidate.size_bytes, http_status=201
    )
    return record


def test_accepted_cyrillic_upload_is_renamed_and_completed_without_another_post(tmp_path, czech_row, monkeypatch):
    setup_transfer(monkeypatch)
    original = "Семнадцать мгновений весны S01E01 1 серия 1080p CZ Dabing"
    wanted = "Semnadtsat' mgnoveniy vesny S01E01 1 seriya 1080p CZ Dabing"
    czech_row["display_name"] = wanted
    state = VariantState(tmp_path / "uploads.json", "cz")
    record = accepted(state, czech_row, "777", original)
    monkeypatch.setattr(transfer, "owned_name", lambda *_: "S01E01 1 1080p CZ Dabing.mkv")
    renamed = []
    monkeypatch.setattr(transfer, "rename_video", lambda _, video_id, name: renamed.append((video_id, name)))
    monkeypatch.setattr(transfer.prehrajto, "relay_upload", lambda *_, **__: pytest.fail("Accepted bytes must not be sent again"))
    assert run(czech_row, state)["uploaded_or_reconciled"] == 1
    assert renamed == [("777", wanted)]
    assert record["upload"]["display_name"] == wanted
    assert record["completion_evidence"]["receipt"]["http_status"] == 201


def test_incomplete_receipt_cannot_rename_or_confirm_target(tmp_path, czech_row, monkeypatch):
    state = VariantState(tmp_path / "uploads.json", "cz")
    record = accepted(state, czech_row, "777", "Show S01E01 Pilot 1080p CZ Dabing")
    record["transfer_receipt"]["source_bytes_read"] -= 1
    monkeypatch.setattr(transfer, "owned_name", lambda *_: pytest.fail("Incomplete transfer cannot be reconciled"))
    assert not transfer.confirm_received_target(object(), record, "Show S01E01 Pilot 1080p CZ Dabing")


def test_outside_title_change_is_not_silently_overwritten(tmp_path, czech_row, monkeypatch):
    state = VariantState(tmp_path / "uploads.json", "cz")
    record = accepted(state, czech_row, "777", "Show S01E01 Pilot 1080p CZ Dabing")
    monkeypatch.setattr(transfer, "owned_name", lambda *_: "Other show S01E01 Pilot 1080p CZ Dabing")
    monkeypatch.setattr(transfer, "rename_video", lambda *_: pytest.fail("An outside edit requires review"))
    with pytest.raises(TargetPending):
        transfer.confirm_received_target(object(), record, "Show S01E01 Pilot 1080p CZ Dabing")


def test_one_owned_target_timeout_does_not_stop_next_episode(tmp_path, czech_row, monkeypatch):
    setup_transfer(monkeypatch)
    state = VariantState(tmp_path / "uploads.json", "cz")
    first, second = copy.deepcopy(czech_row), copy.deepcopy(czech_row)
    first["display_name"] = "Show S01E01 Pilot 1080p CZ Dabing"
    second["identity"] = "42:1:2"
    second["episode"].update(episode=2, episode_id=101)
    second["display_name"] = "Show S01E02 Second 1080p CZ Dabing"
    a = accepted(state, first, "777", first["display_name"])
    b = accepted(state, second, "778", second["display_name"])

    def owned(_, video_id):
        if video_id == "777":
            unavailable = requests.Response()
            unavailable.status_code = 504
            unavailable.raise_for_status()
        return second["display_name"]

    monkeypatch.setattr(transfer, "owned_name", owned)
    monkeypatch.setattr(transfer.prehrajto, "relay_upload", lambda *_, **__: pytest.fail("Neither accepted transfer needs another POST"))
    pause = Event()
    assert run([first, second], state, transient_pause=pause)["uploaded_or_reconciled"] == 1
    assert not pause.is_set()
    assert a.get("prepared_target") and a.get("transfer_receipt") and not a.get("upload")
    assert b["upload"]["target_video_id"] == "778"


@pytest.mark.parametrize("alias", [False, True])
def test_ledger_duplicate_requires_no_network(tmp_path, czech_row, monkeypatch, alias):
    czech_row["display_name"] = "The Big Bang Theory S01E01 Pilot CZ Dabing"
    episode = Episode.from_dict(czech_row["episode"])
    path = tmp_path / "uploads.json"
    initial = VariantState(path, "cz")
    assert initial.claim(episode, "original")
    initial.success(episode, "777", czech_row["display_name"])
    if alias:
        czech_row["identity"] = "43:1:1"
        czech_row["episode"].update(series_id=43, episode_id=101)

    def unexpected_network(*_):
        pytest.fail("A ledger duplicate must be rejected before authentication")

    monkeypatch.setattr(transfer.EpisodeSourceProvider, "authenticated", unexpected_network)
    assert run(czech_row, VariantState(path, "cz"), target_login=unexpected_network)["uploaded_or_reconciled"] == 0
    assert list(VariantState(path, "cz").data["episodes"]) == [episode.identity]


def test_gateway_receipt_completes_upload_when_profile_search_times_out(tmp_path, czech_row, monkeypatch):
    state = VariantState(tmp_path / "uploads.json", "cz")
    name = "The Big Bang Theory S01E01 Pilot 1080p CZ Dabing"
    czech_row["display_name"] = name
    monkeypatch.setattr(transfer.EpisodeSourceProvider, "authenticated", lambda *_: SimpleNamespace(session=object()))
    media = b"x" * (1024 * 1024)
    czech_row["selected"]["size_bytes"] = len(media)
    monkeypatch.setattr(
        transfer, "prepare_source", lambda _, candidate, __: replace(candidate, download_url="https://source.invalid/video")
    )
    monkeypatch.setattr(transfer.FreshSourceSession, "get", lambda *_, **__: SimpleNamespace(
        status_code=200, headers={"Content-Length": str(len(media))}, raw=BytesIO(media), close=lambda: None
    ))
    monkeypatch.setattr(transfer.prehrajto, "prepare_video", lambda *_, **__: (
        "777", dict(response="", project="", nonce="", params="", signature="")
    ))

    def accept_gateway(*_, data, **__):
        while data.read(64 * 1024):
            pass
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr(transfer.requests, "post", accept_gateway)
    requests_made = []

    def get(url, **kwargs):
        requests_made.append(url)
        result = requests.Response()
        result.url = url
        result.status_code = 200 if url.endswith("/uprava-slozky-videa") else 504
        result._content = f"<h1>Změna složky videa</h1><h2>{name}</h2>".encode()
        return result

    assert run(czech_row, state, target_login=lambda: SimpleNamespace(get=get))["uploaded_or_reconciled"] == 1
    record = VariantState(state.path, "cz").data["episodes"][czech_row["identity"]]
    assert record["upload"]["target_video_id"] == "777"
    assert record["completion_evidence"]["receipt"]["http_status"] == 201
    assert all(url.endswith("/uprava-slozky-videa") for url in requests_made)
