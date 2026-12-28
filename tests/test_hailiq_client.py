"""The real HailIQ client against a local stand-in server: requests, replies and refusals."""

import email
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fakes import FakeCloud, tone_wav
from pydub import AudioSegment
from scripts import read_wav

from voicewright.config import ConfigError, hailiq_settings, load_config
from voicewright.engines import made_by, models_used
from voicewright.hailiq import (
    MAX_CHUNK,
    MAX_WORDS,
    ROUTES,
    CloudAudio,
    CloudModels,
    CloudUnavailable,
    HailIQClient,
    joined_wav,
    split_text,
    words_spoken,
)

KEY = "hq_test"
CLIP = tone_wav(300)


class StandIn:
    """A local HTTP server in HailIQ's place, with one scripted answer."""

    def __init__(self):
        """Start on a free port, answering with a clip."""
        self.requests: list[dict] = []
        self.status, self.headers, self.body = 200, {"X-HailIQ-Model": "deepinfra/x"}, CLIP
        outer = self

        class Handler(BaseHTTPRequestHandler):
            """Records each request and gives the scripted answer."""

            def answer(self):
                """Handle a GET or a POST. Writes the reply to the socket."""
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                outer.requests.append(
                    {"path": self.path, "headers": dict(self.headers), "body": body}
                )
                self.send_response(outer.status)
                for name, value in outer.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(outer.body)))
                self.end_headers()
                self.wfile.write(outer.body)

            do_GET = do_POST = answer

            def log_message(self, *args):
                """Keep the test output quiet.

                Args:
                    *args: What would be logged.
                """

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def refuse(self, status: int, message: str) -> None:
        """Answer with an error in HailIQ's shape from now on.

        Args:
            status: HTTP status.
            message: HailIQ's explanation.
        """
        self.status = status
        self.body = json.dumps({"error": {"message": message}}).encode()

    def lists(self, *models: tuple[str, str, str, str]) -> None:
        """Answer with a model list from now on.

        Args:
            *models: Kind, alias, tier and data policy of each.
        """
        data = [
            {"id": alias, "kind": kind, "models": [{"model": "m", "tier": tier, "data": policy}]}
            for kind, alias, tier, policy in models
        ]
        self.body = json.dumps({"data": data}).encode()


@pytest.fixture
def hailiq():
    """A stand-in server, stopped after the test.

    Yields:
        The server.
    """
    server = StandIn()
    yield server
    server.server.shutdown()
    server.server.server_close()


@pytest.fixture
def client(hailiq):
    """The real client, pointed at the stand-in.

    Returns:
        The client.
    """
    return HailIQClient(lambda: (hailiq.url + "/", KEY), "config.toml as hailiq_key")


def test_design_sends_the_description(client, hailiq):
    """A design request carries the key, the aliases, the route's rules and text beyond ASCII."""
    audio = client.design(ROUTES["paid"], "A calm voice", "Héllo")

    assert audio == CloudAudio(CLIP, "deepinfra/x")
    (sent,) = hailiq.requests
    assert sent["path"] == "/v1/audio/voices/design"
    assert sent["headers"]["Authorization"] == f"Bearer {KEY}"
    assert json.loads(sent["body"]) == {
        "model": "voice-design",
        "description": "A calm voice",
        "input": "Héllo",
        "response_format": "wav",
        "mode": "paid",
        "privacy": "no-train",
    }


def test_clone_sends_the_clip_as_a_form(client, hailiq):
    """A clone request is a form HailIQ can parse, with the clip byte for byte."""
    audio = client.clone(ROUTES["free"], "Héllo\nthere", CLIP, 0.7, 0.0)

    assert audio.wav == CLIP
    (sent,) = hailiq.requests
    assert sent["path"] == "/v1/audio/speech/clone"
    head = f"Content-Type: {sent['headers']['Content-Type']}\r\n\r\n".encode()
    parts = {
        part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
        for part in email.message_from_bytes(head + sent["body"]).get_payload()
    }
    assert parts.pop("reference") == CLIP
    assert {name: value.decode() for name, value in parts.items()} == {
        "model": "voice-clone",
        "input": "Héllo\nthere",
        "exaggeration": "0.7",
        "cfg": "0.0",
        "response_format": "wav",
        "mode": "free",
        "privacy": "open",
    }


@pytest.mark.parametrize(
    ("status", "message", "said"),
    [
        (401, "bad key", "refused VoiceWrightIQ's key; check config.toml as hailiq_key"),
        (402, "Monthly cap reached.", "HailIQ said: Monthly cap reached"),
        (503, "", "HTTP 503"),
    ],
)
def test_refusals_are_plain_sentences(client, hailiq, status, message, said):
    """HailIQ's own explanation reaches the user, or at least the status does."""
    hailiq.refuse(status, message)
    with pytest.raises(CloudUnavailable, match=said):
        client.design(ROUTES["paid"], "A calm voice", "Hello")


def test_a_redirect_is_not_followed(client, hailiq):
    """Following one would hand the key to another address."""
    hailiq.status, hailiq.headers = 302, {"Location": f"{hailiq.url}/elsewhere"}
    with pytest.raises(CloudUnavailable, match="HTTP 302"):
        client.design(ROUTES["paid"], "A calm voice", "Hello")
    assert len(hailiq.requests) == 1, "the key went to one address only"


def test_an_unreachable_hailiq_and_a_missing_key(hailiq):
    """Both are explained, and neither crashes the engine list."""
    hailiq.server.shutdown()
    hailiq.server.server_close()
    gone = HailIQClient(lambda: (hailiq.url, KEY), "config.toml")
    with pytest.raises(CloudUnavailable, match="can't reach HailIQ at"):
        gone.design(ROUTES["paid"], "A calm voice", "Hello")
    assert set(gone.missing()) == {"free", "paid"}

    without = HailIQClient(lambda: (hailiq.url, ""), "config.toml")
    assert not without.is_set_up()
    with pytest.raises(CloudUnavailable, match="need a HailIQ key"):
        without.design(ROUTES["paid"], "A calm voice", "Hello")


def test_an_engine_needs_a_model_for_both_kinds_that_its_route_allows(client, hailiq):
    """An engine is offered only if it can design and speak within its price and privacy rules."""
    design, clone = ("design", "voice-design"), ("clone", "voice-clone")
    hailiq.lists((*design, "paid", "no-train"), (*clone, "paid", "no-train"))
    assert set(client.missing()) == {"free"}
    hailiq.lists((*design, "paid", "no-train"), (*clone, "paid", "may-train"))
    assert set(client.missing()) == {"free", "paid"}, "paid promises no training"
    hailiq.lists((*design, "free", "may-train"), (*clone, "free", "may-train"))
    assert set(client.missing()) == {"paid"}
    hailiq.lists((*design, "free", "may-train"))
    assert set(client.missing()) == {"free", "paid"}
    hailiq.body = b"[]"
    assert set(client.missing()) == {"free", "paid"}


def test_a_long_line_is_spoken_in_pieces_and_joined(client, hailiq, tmp_path):
    """Every piece is sent, and the result holds all of their audio."""
    clip = tmp_path / "clip.wav"
    clip.write_bytes(CLIP)
    text = "The storm had been building all afternoon. " * 30
    with CloudModels(client, "paid").speech() as speech:
        wav = speech.speak(text, clip, 0.5, 0.5)
        assert speech.models == ["deepinfra/x"]

    assert len(hailiq.requests) == len(split_text(text)) > 1
    one, whole = read_wav(CLIP), read_wav(wav)
    assert whole[1:] == (24_000, 1, 2)
    assert len(whole[0]) == len(one[0]) * len(hailiq.requests)


@pytest.mark.parametrize("wav", [b"", b"not audio", CLIP[:44]])
def test_audio_that_cant_be_read(wav):
    """A reply that isn't audio is an error, not a broken clip."""
    with pytest.raises(CloudUnavailable, match="can't read"):
        joined_wav([wav])


@pytest.mark.parametrize(
    "text",
    [
        "Short.",
        "One sentence. " * 200,
        "words without any end " * 200,
        "x" * (MAX_CHUNK * 2 + 1),
        '"Stop!" she said. ' * 100,
        "I am in a big old hut. " * 40,
        "Call 5550123 or 5550199 now, " * 20,
        "7" * 400,
    ],
)
def test_splitting_keeps_every_word_in_order(text):
    """No piece is over a limit, and nothing is lost or moved."""
    pieces = split_text(text)
    assert all(0 < len(piece) <= MAX_CHUNK for piece in pieces)
    assert all(words_spoken(piece) <= MAX_WORDS for piece in pieces)
    assert "".join("".join(pieces).split()) == "".join(text.split())


def test_settings_come_from_the_config_file_and_the_environment_wins(write_config, monkeypatch):
    """Both sources work, and spaces around a value don't matter."""
    path = write_config(hailiq_url=" http://gateway:1/v1 ", hailiq_key=" hq_file ")
    assert hailiq_settings(path) == ("http://gateway:1/v1", "hq_file")
    monkeypatch.setenv("HAILIQ_KEY", "hq_env")
    monkeypatch.setenv("HAILIQ_URL", "https://other/v1")
    assert hailiq_settings(path) == ("https://other/v1", "hq_env")


def test_a_config_from_before_the_cloud_engines_still_loads(write_config):
    """A 1.0.0 config file needs no change."""
    config = load_config(write_config())
    assert config.hailiq_key == "" and config.hailiq_url.startswith("http")


@pytest.mark.parametrize(
    "wrong",
    [
        {"hailiq_url": "voyager:8080"},
        {"hailiq_url": 5},
        {"hailiq_url": "http://["},
        {"hailiq_key": 5},
    ],
)
def test_wrong_settings_say_what_to_fix(write_config, wrong):
    """The error names the setting that is wrong."""
    with pytest.raises(ConfigError, match=next(iter(wrong))):
        load_config(write_config(**wrong))


def test_a_piece_without_sound_fails_the_whole_line():
    """A silent answer among good ones would otherwise drop part of the text unnoticed."""
    with pytest.raises(CloudUnavailable, match="can't read"):
        joined_wav([CLIP, CLIP[:40] + bytes(4), CLIP])


def test_speech_as_long_as_the_model_allows_counts_as_cut_off(client, hailiq, tmp_path):
    """A clip that reaches the limit lost its end, so the job fails instead of keeping it."""
    clip = tmp_path / "clip.wav"
    clip.write_bytes(CLIP)
    hailiq.body = AudioSegment.silent(40_000).export(format="wav").read()
    with (
        CloudModels(client, "paid").speech() as speech,
        pytest.raises(CloudUnavailable, match="end was cut off"),
    ):
        speech.speak("Hello.", clip, 0.5, 0.5)


def test_every_model_that_spoke_part_of_a_line_is_named(tmp_path):
    """HailIQ may answer each piece with another model; the record lists all of them."""

    class Alternating(FakeCloud):
        """A fake HailIQ that answers with two models in turn."""

        def clone(self, *args) -> CloudAudio:
            """Speak one piece.

            Args:
                *args: What was asked.

            Returns:
                The speech, from model 0 or 1.
            """
            return CloudAudio(super().clone(*args).wav, f"model-{len(self.calls) % 2}")

    clip = tmp_path / "clip.wav"
    clip.write_bytes(CLIP)
    models = CloudModels(Alternating(), "paid")
    with models.speech() as speech:
        speech.speak("The storm had been building all afternoon. " * 30, clip, 0.5, 0.5)
        assert models_used(speech) == ["model-1", "model-0"]
        assert made_by(models, speech).model == "model-1, model-0"
        speech.speak("Hello.", clip, 0.5, 0.5)
        assert len(models_used(speech)) == 1, "only the last line's"


@pytest.mark.parametrize("key", ["hq_one\nhq_two", "hq_one two", "hq_\u00e9"])
def test_a_broken_key_is_never_quoted_or_sent(hailiq, key):
    """The key must not reach the page through an error message."""
    broken = HailIQClient(lambda: (hailiq.url, key), "config.toml")
    with pytest.raises(CloudUnavailable, match="a character no key has") as error:
        broken.design(ROUTES["paid"], "A calm voice", "Hello")
    assert "hq_" not in str(error.value) and hailiq.requests == []


def test_a_key_is_not_sent_anywhere_while_the_config_file_is_broken(write_config, monkeypatch):
    """A key from the environment must not go to the default address by mistake."""
    path = write_config()
    path.write_text("hailiq_url = \n")
    monkeypatch.setenv("HAILIQ_KEY", "hq_env")
    assert hailiq_settings(path) == ("", "hq_env")
    client = HailIQClient(lambda: hailiq_settings(path), "config.toml")
    assert client.is_set_up()
    assert "mistake" in client.missing()["paid"]


def test_a_key_that_may_not_pay_cant_use_the_paid_engine(client, hailiq):
    """HailIQ lists paid models to every app and says apart whether this one may use them."""
    hailiq.lists(
        ("design", "voice-design", "paid", "no-train"), ("clone", "voice-clone", "paid", "no-train")
    )
    for allowed, expected in ((True, None), (False, "HailIQ doesn't allow paid models")):
        reply = json.loads(hailiq.body) | {"paid_allowed": allowed}
        hailiq.body = json.dumps(reply).encode()
        assert (client.missing().get("paid") or "").startswith(expected or "")
        assert ("paid" in client.missing()) is (not allowed)
