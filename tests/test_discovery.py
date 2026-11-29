import copy
import pytest
from types import SimpleNamespace

from lenka_sync.series.models import Episode
from lenka_sync.media.models import Candidate
from lenka_sync.media.sdilej import SdilejError
from lenka_sync.series.subtitle_media import SubtitleUnavailable

from lenka_sync.discovery import EnglishDiscovery
from lenka_sync.language import WhisperLanguageDetector, LanguageDetectionError


def test_first_default_audio_cannot_be_proven_by_secondary_english(czech_row, monkeypatch):
    candidate = Candidate.from_dict(czech_row["selected"])
    candidate.download_url = "https://private.invalid/original"
    provider = SimpleNamespace(_get=lambda _: SimpleNamespace(text=""), session=object())
    monkeypatch.setattr("lenka_sync.discovery.parse_detail_html", lambda _, __: candidate)
    monkeypatch.setattr("lenka_sync.discovery.resolve_original", lambda _, detail: detail)
    payload = {
        "streams": [
            dict(codec_type="video", width=1920, height=1080),
            dict(codec_type="audio", tags={"language": "ces"}),
            dict(codec_type="audio", tags={"language": "eng"}),
        ],
        "format": {"duration": 1320},
    }
    discovery = EnglishDiscovery(provider, None, probe=lambda _: payload)
    assert discovery.verify(Episode.from_dict(czech_row["episode"]), candidate, 99999999) is None


def test_original_audio_language_follows_series_metadata(czech_row, monkeypatch):
    from lenka_sync.policy import POLICY, upload_eligible

    candidate = Candidate.from_dict(czech_row["selected"])
    candidate.download_url = "https://private.invalid/original"
    provider = SimpleNamespace(_get=lambda _: SimpleNamespace(text=""), session=object(), search=lambda _: [candidate])
    monkeypatch.setattr("lenka_sync.discovery.parse_detail_html", lambda _, __: candidate)
    monkeypatch.setattr("lenka_sync.discovery.resolve_original", lambda _, detail: detail)

    def no_subtitles(*_, **__):
        raise SubtitleUnavailable("source_czech_text_missing")

    monkeypatch.setattr("lenka_sync.discovery.extract_original", no_subtitles)
    media = {"streams": [dict(codec_type="video", width=1920, height=1080),
                         dict(codec_type="audio", tags={"language": "spa"})], "format": {"duration": 1320}}
    detector = SimpleNamespace(detect_consensus=lambda *_, **kwargs: (kwargs["preferred_language"], 0.99))
    discovery = EnglishDiscovery(provider, detector, probe=lambda _: media, visual=lambda *_, **__: {})
    found = discovery.discover(czech_row, {"original_title": "The Big Bang Theory", "original_language": "es"})
    selected, proof = found["en_plain"]
    assert selected.audio_language == "es"
    row = {**czech_row, "variant": "en_plain", "selected": selected.to_dict(), "subtitles": proof,
           "original_language": "es", "lenka_policy": POLICY}
    assert upload_eligible(row)
    row["selected"]["audio_language"] = "en"
    assert not upload_eligible(row)


def test_czech_original_is_already_covered_by_the_czech_variant(czech_row):
    discovery = EnglishDiscovery(None, None)
    assert discovery.discover(czech_row, {"original_language": "cs"}) == {}


def test_incomplete_scan_cannot_choose_subtitle_free_fallback(czech_row):
    first = Candidate.from_dict(czech_row["selected"])
    second = copy.deepcopy(first)
    second.source_id = "456"
    provider = SimpleNamespace(search=lambda _: [first, second])
    discovery = EnglishDiscovery(provider, None)

    def verify(_, candidate, __):
        if candidate.source_id == "456":
            raise SubtitleUnavailable("source_media_timeout")
        return candidate, {"method": "none"}

    discovery.verify = verify
    with pytest.raises(SdilejError):
        discovery.discover(czech_row, {"english_title": "The Big Bang Theory"})


def test_incomplete_scan_cannot_choose_subtitled_source_either(czech_row):
    first = Candidate.from_dict(czech_row["selected"])
    second = copy.deepcopy(first)
    second.source_id = "456"
    discovery = EnglishDiscovery(SimpleNamespace(search=lambda _: [first, second]), None)

    def verify(_, candidate, __):
        if candidate.source_id == "456":
            raise SubtitleUnavailable("source_media_timeout")
        return candidate, {"method": "original_text", "sha256": "a" * 64}

    discovery.verify = verify
    with pytest.raises(SdilejError):
        discovery.discover(czech_row, {"english_title": "The Big Bang Theory"})


def test_higher_plain_resolution_keeps_lower_subtitled_variant(czech_row):
    candidate = Candidate.from_dict(czech_row["selected"])
    high = copy.deepcopy(candidate)
    high.source_id, high.width, high.height = "999", 3840, 2160
    discovery = EnglishDiscovery(SimpleNamespace(search=lambda _: [high, candidate]), None)
    discovery.verify = lambda _, selected, __: (
        selected,
        {"method": "none" if selected.source_id == "999" else "original_text"},
    )
    found = discovery.discover(czech_row, {"english_title": "The Big Bang Theory"})
    assert found["en"][0].source_id == "123"
    assert found["en_plain"][0].source_id == "999"


def test_smaller_plain_file_keeps_larger_subtitled_variant(czech_row):
    subtitled = Candidate.from_dict(czech_row["selected"])
    smaller = copy.deepcopy(subtitled)
    smaller.source_id, smaller.size_bytes = "999", subtitled.size_bytes - 1
    discovery = EnglishDiscovery(SimpleNamespace(search=lambda _: [subtitled, smaller]), None)
    discovery.verify = lambda _, selected, __: (
        selected,
        {"method": "none" if selected.source_id == "999" else "original_text"},
    )
    found = discovery.discover(czech_row, {"english_title": "The Big Bang Theory"})
    assert found["en"][0].source_id == "123"
    assert found["en_plain"][0].source_id == "999"


def test_equal_quality_also_keeps_both_subtitle_variants(czech_row):
    subtitled = Candidate.from_dict(czech_row["selected"])
    bare = copy.deepcopy(subtitled)
    bare.source_id = "001"
    discovery = EnglishDiscovery(SimpleNamespace(search=lambda _: [bare, subtitled]), None)
    discovery.verify = lambda _, selected, __: (
        selected,
        {"method": "none" if selected.source_id == "001" else "original_text"},
    )
    found = discovery.discover(czech_row, {"english_title": "The Big Bang Theory"})
    assert found["en"][0].source_id == "123"
    assert found["en_plain"][0].source_id == "001"


def test_complete_scan_allows_highest_resolution_without_subtitles(czech_row):
    candidate = Candidate.from_dict(czech_row["selected"])
    discovery = EnglishDiscovery(SimpleNamespace(search=lambda _: [candidate]), None)
    discovery.verify = lambda _, selected, __: (selected, {"method": "none"})
    assert discovery.discover(czech_row, {"english_title": "The Big Bang Theory"}) == {
        "en_plain": (candidate, {"method": "none"}),
    }


def test_each_subtitle_variant_selects_highest_resolution_then_smallest_file(czech_row):
    candidates, methods = [], {}
    for index, method in enumerate(["original_text", "none"], start=1):
        for offset, (width, height, size) in enumerate([(1920, 1080, 1), (3840, 2160, 900), (3840, 2160, 600)]):
            candidate = Candidate.from_dict(czech_row["selected"])
            candidate.source_id = str(index * 10 + offset)
            candidate.width, candidate.height, candidate.size_bytes = width, height, size
            candidates.append(candidate)
            methods[candidate.source_id] = method
    discovery = EnglishDiscovery(SimpleNamespace(search=lambda _: candidates), None)
    discovery.verify = lambda _, candidate, __: (candidate, {"method": methods[candidate.source_id]})
    found = discovery.discover(czech_row, {"english_title": "The Big Bang Theory"})
    assert {variant: result[0].source_id for variant, result in found.items()} == {"en": "12", "en_plain": "22"}


def test_speech_requires_two_agreeing_first_track_samples(monkeypatch):
    detector = WhisperLanguageDetector(seconds=30)
    samples = iter([("cs", 0.99), ("cs", 0.97), ("en", 0.99)])
    monkeypatch.setattr(detector, "_detect_at", lambda *_: next(samples))
    assert detector.detect_consensus("private", 300, preferred_language="en")[0] == "cs"
    assert detector.audio_stream == "0:a:0"
    samples = iter([("cs", 0.99), ("de", 0.97), ("en", 0.99)])
    with pytest.raises(LanguageDetectionError):
        detector.detect_consensus("private", 300, preferred_language="en")


def test_short_episode_samples_stay_inside_original(monkeypatch):
    detector = WhisperLanguageDetector(seconds=20)
    offsets = []

    def sample(_, offset):
        offsets.append(offset)
        return "en", 0.99

    monkeypatch.setattr(detector, "_detect_at", sample)
    detector.detect_consensus("private", 100)
    assert offsets == [25, 50, 75]


def test_single_czech_source_is_probed_once_across_duplicate_search_rows(czech_row, monkeypatch):
    from lenka_sync.series.episodes import EpisodeSourceProvider
    from lenka_sync.media.models import Candidate, LanguageTier
    from lenka_sync.series import quality

    item = Episode.from_dict(czech_row["episode"])
    source = Candidate("123", "https://sdilej.cz/123/test.mkv",
                       f"{item.series_title} {item.code} CZ", width=1280, height=720,
                       size_bytes=800_000_000, duration_sec=1320)
    source.language_tier = LanguageTier.CZECH_AUDIO
    provider = EpisodeSourceProvider(None, detector=object(), request_gap_seconds=0)
    media_checks = []
    audio_checks = []
    monkeypatch.setattr(provider, "_search_page",
                        lambda *_: {"candidates": [source.to_dict()] * 2, "next": None})
    def inspect(_episode, candidate):
        media_checks.append(candidate.source_id)
        return candidate

    def verify(_episode, candidate):
        audio_checks.append(candidate.source_id)
        return candidate

    def unexpected_rank(*args, **kwargs):
        pytest.fail("A single candidate should not need a comparative key")

    monkeypatch.setattr(provider, "_inspect", inspect)
    monkeypatch.setattr(provider, "_verify_language", verify)
    monkeypatch.setattr(quality, "sorted", unexpected_rank, raising=False)
    selected = provider.discover(item)
    assert selected.source_id == "123"
    assert media_checks == audio_checks == ["123"]
