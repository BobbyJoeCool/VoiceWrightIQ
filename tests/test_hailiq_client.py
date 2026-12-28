"""The real HailIQ client against a local stand-in server: requests, replies and refusals."""

import email
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fakes import tone_wav
from scripts import read_wav

from voicewright.config import ConfigError, hailiq_settings, load_config
from voicewright.hailiq import (
    MAX_CHUNK,
    ROUTES,
    CloudAudio,
    CloudModels,
    CloudUnavailable,
    HailIQClient,
    joined_wav,
    split_text,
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
        (401, "bad key", "refused Voicewright's key; check config.toml as hailiq_key"),
        (402, "Monthly cap reached.", "HailIQ said: Monthly cap reached"),
        (503, "", "HTTP 503"),
    ],
)
def test_refusals_are_plain_sentences(client, hailiq, status, message, said):
    hailiq.refuse(status, message)
    with pytest.raises(CloudUnavailable, match=said):
        client.design(ROUTES["paid"], "A calm voice", "Hello")


def test_a_redirect_is_not_followed(client, hailiq):
    hailiq.status, hailiq.headers = 302, {"Location": f"{hailiq.url}/elsewhere"}
    with pytest.raises(CloudUnavailable, match="HTTP 302"):
        client.design(ROUTES["paid"], "A calm voice", "Hello")
    assert len(hailiq.requests) == 1, "the key went to one address only"


def test_an_unreachable_hailiq_and_a_missing_key(hailiq):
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
    clip = tmp_path / "clip.wav"
    clip.write_bytes(CLIP)
    text = "The storm had been building all afternoon. " * 30
    with CloudModels(client, "paid").speech() as speech:
        wav = speech.speak(text, clip, 0.5, 0.5)
        assert speech.model == "deepinfra/x"

    assert len(hailiq.requests) == len(split_text(text)) > 1
    one, whole = read_wav(CLIP), read_wav(wav)
    assert whole[1:] == (24_000, 1, 2)
    assert len(whole[0]) == len(one[0]) * len(hailiq.requests)


@pytest.mark.parametrize("wav", [b"", b"not audio", CLIP[:44]])
def test_audio_that_cant_be_read(wav):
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
    ],
)
def test_splitting_keeps_every_word_in_order(text):
    pieces = split_text(text)
    assert all(0 < len(piece) <= MAX_CHUNK for piece in pieces)
    assert "".join("".join(pieces).split()) == "".join(text.split())


def test_settings_come_from_the_config_file_and_the_environment_wins(write_config, monkeypatch):
    path = write_config(hailiq_url=" http://gateway:1/v1 ", hailiq_key=" hq_file ")
    assert hailiq_settings(path) == ("http://gateway:1/v1", "hq_file")
    monkeypatch.setenv("HAILIQ_KEY", "hq_env")
    monkeypatch.setenv("HAILIQ_URL", "https://other/v1")
    assert hailiq_settings(path) == ("https://other/v1", "hq_env")


def test_a_config_from_before_the_cloud_engines_still_loads(write_config):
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
    with pytest.raises(ConfigError, match=next(iter(wrong))):
        load_config(write_config(**wrong))
