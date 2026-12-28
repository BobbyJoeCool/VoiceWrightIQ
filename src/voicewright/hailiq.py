"""The cloud engines: designing and speaking Voices through HailIQ, a self-hosted AI gateway.

HailIQ holds the provider keys and picks the model; VoiceWrightIQ holds only HailIQ's address and
its own key. CloudModels has the ModelManager's shape, so every job runs on either one. The
clips come back as standard WAV and are kept on this Mac like any other, so a Voice designed in
the cloud can be spoken here, and the other way round.

Nothing is ever sent unless the user picked a cloud engine for that job, and a cloud failure is
an error, never a quiet switch to another engine (ADR 0004).
"""

import contextlib
import http.client
import io
import json
import re
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pydub import AudioSegment
from pydub.exceptions import PydubException

from voicewright.qwen_voice_design import instruction

LOCAL = "local"
FREE = "free"
PAID = "paid"

# The HailIQ aliases VoiceWrightIQ asks for, by the kind HailIQ lists them under.
DESIGN_ALIAS = "voice-design"
CLONE_ALIAS = "voice-clone"
ALIASES = {"design": DESIGN_ALIAS, "clone": CLONE_ALIAS}

# HailIQ gives one request two minutes; a little more, so its own explanation gets here.
TIMEOUT = 150
# Only for asking what HailIQ offers: the page waits for this when it opens.
LIST_TIMEOUT = 5
# About three times the audio of the longest piece of text sent.
MAX_REPLY = 64 * 1024 * 1024
# Chatterbox cuts a reading off after about 40 seconds. This many characters stay well under.
MAX_CHUNK = 500
# Short words and numbers take longer to say than their letters suggest, so words count too:
# at a slow two words a second, this many take 30 seconds.
MAX_WORDS = 60
# Speech this long, in seconds, was most likely stopped by the model's limit, mid-sentence.
CUT_OFF_AT = 39
# The hosted model takes exaggeration up to 1; the one on this Mac goes up to 2.
MAX_EXAGGERATION = 1.0


class CloudUnavailable(Exception):
    """A cloud engine couldn't do the work. The message is shown to the user as written."""


@dataclass(frozen=True)
class Route:
    """What a cloud engine tells HailIQ about where a request may go.

    Attributes:
        mode: HailIQ's cost mode: `free` never calls a paid model, `paid` calls only those.
        privacy: `open`, or `no-train` for providers that don't train on what they are sent.
    """

    mode: str
    privacy: str


ROUTES = {FREE: Route("free", "open"), PAID: Route("paid", "no-train")}


@dataclass(frozen=True)
class CloudAudio:
    """Audio from HailIQ.

    Attributes:
        wav: The audio, a WAV file.
        model: The model that made it, if HailIQ said.
    """

    wav: bytes
    model: str | None


class Cloud(Protocol):
    """What the app needs from HailIQ. Tests use a fake with the same methods."""

    def is_set_up(self) -> bool:
        """Tell whether there is a HailIQ key.

        Returns:
            Whether the cloud engines can be offered at all.
        """

    def missing(self) -> dict[str, str]:
        """Find out which cloud engines can't be used now. Calls HailIQ.

        Returns:
            Why, by engine; empty when both can.
        """

    def design(self, route: Route, description: str, text: str) -> CloudAudio:
        """Make a clip of a voice from its description. Calls HailIQ.

        Args:
            route: Where the request may go.
            description: What the voice sounds like.
            text: What the clip says.

        Returns:
            The clip.

        Raises:
            CloudUnavailable: HailIQ couldn't do it.
        """

    def clone(
        self, route: Route, text: str, reference: bytes, exaggeration: float, cfg: float
    ) -> CloudAudio:
        """Speak in the voice of a clip. Calls HailIQ.

        Args:
            route: Where the request may go.
            text: What to say.
            reference: The Reference clip, a WAV file.
            exaggeration: How expressive the reading is.
            cfg: How closely it keeps to the clip's pace.

        Returns:
            The speech.

        Raises:
            CloudUnavailable: HailIQ couldn't do it.
        """


class CloudModels:
    """The ModelManager's shape on a cloud engine: nothing is loaded, so nothing is unloaded."""

    loaded = None  # the model in this Mac's memory: a cloud engine borrows none
    starting = "Sending the description to HailIQ"
    max_exaggeration = MAX_EXAGGERATION

    def __init__(self, cloud: Cloud, engine: str):
        """Use one cloud engine.

        Args:
            cloud: The HailIQ client.
            engine: FREE or PAID.
        """
        self.engine = engine
        self._cloud = cloud

    @contextlib.contextmanager
    def speech(self) -> Iterator["CloudSpeech"]:
        """Speak in the cloud.

        Yields:
            The speech engine.
        """
        yield CloudSpeech(self._cloud, ROUTES[self.engine])

    @contextlib.contextmanager
    def voice_design(self) -> Iterator["CloudVoiceDesign"]:
        """Design voices in the cloud.

        Yields:
            The voice design engine.
        """
        yield CloudVoiceDesign(self._cloud, ROUTES[self.engine])


class CloudSpeech:
    """A speech engine that sends each line, with its Reference clip, to HailIQ."""

    def __init__(self, cloud: Cloud, route: Route):
        """Speak over one route.

        Args:
            cloud: The HailIQ client.
            route: Where the requests may go.
        """
        self.models: list[str] = []  # every model that spoke part of the last text
        self._cloud = cloud
        self._route = route

    def speak(self, text: str, reference_clip: Path, exaggeration: float, cfg: float) -> bytes:
        """Say `text` in the voice of `reference_clip`. One request per piece of a long text.

        Args:
            text: What to say.
            reference_clip: The Emotion preset's clip.
            exaggeration: The preset's exaggeration.
            cfg: The preset's cfg.

        Returns:
            Standard WAV.

        Raises:
            CloudUnavailable: HailIQ couldn't do it, or the end of a piece was cut off.
        """
        reference = reference_clip.read_bytes()
        spoken = []
        self.models = []
        for piece in split_text(text):
            audio = self._cloud.clone(self._route, piece, reference, exaggeration, cfg)
            if audio.model and audio.model not in self.models:
                self.models.append(audio.model)
            spoken.append(audio.wav)
        return joined_wav(spoken, cut_off_at=CUT_OFF_AT)

    def close(self) -> None:
        """Do nothing: there is no model in memory to release."""


class CloudVoiceDesign:
    """A voice design engine that sends the description to HailIQ."""

    def __init__(self, cloud: Cloud, route: Route):
        """Design over one route.

        Args:
            cloud: The HailIQ client.
            route: Where the requests may go.
        """
        self.model: str | None = None  # the model that answered last
        self._cloud = cloud
        self._route = route

    def design(self, description: str, text: str, emotion: str | None = None) -> bytes:
        """Say `text` in a voice made from `description`.

        Args:
            description: What the voice sounds like.
            text: What the clip says.
            emotion: The emotion to say it in, if any.

        Returns:
            Standard WAV.

        Raises:
            CloudUnavailable: HailIQ couldn't do it.
        """
        # The same wording the model on this Mac gets, so both design the same kind of clip.
        audio = self._cloud.design(self._route, instruction(description, emotion), text)
        self.model = audio.model
        return joined_wav([audio.wav])

    def close(self) -> None:
        """Do nothing: there is no model in memory to release."""


def words_spoken(text: str) -> int:
    """Estimate how many words a reading of `text` has.

    Args:
        text: What to say.

    Returns:
        The words, with a number counted as one word per digit ("1999" is said as several).
    """
    return sum(max(1, sum(c.isdigit() for c in word)) for word in text.split())


def split_text(text: str, longest: int = MAX_CHUNK, most_words: int = MAX_WORDS) -> list[str]:
    """Cut a text into pieces a hosted model reads to the end, at sentence ends where it can.

    Args:
        text: What to say.
        longest: Most characters in a piece.
        most_words: Most words in a piece, as words_spoken counts them.

    Returns:
        The pieces, in order. Always at least one.
    """

    def fits(piece: str) -> bool:
        """Tell whether a piece is within both limits.

        Args:
            piece: The text.

        Returns:
            Whether it is.
        """
        return len(piece) <= longest and words_spoken(piece) <= most_words

    pieces: list[str] = []
    # Split after the mark that ends a sentence, with any closing quote, keeping both.
    for sentence in re.split(r"(?<=[.!?…])\s+|(?<=[.!?…][\"'”’])\s+", text.strip()):
        # A sentence that is too long by itself is cut between words, and a word that is too
        # long (a pasted address, say) wherever the limit falls.
        words = [sentence] if fits(sentence) else sentence.split()
        for word in words:
            # Every digit may count as a word, so a very long number is cut at the word limit.
            step = longest if fits(word[:longest]) else min(longest, most_words)
            for start in range(0, max(len(word), 1), step):
                part = word[start : start + step]
                if pieces and fits(f"{pieces[-1]} {part}"):
                    pieces[-1] += f" {part}"
                else:
                    pieces.append(part)
    return pieces


def joined_wav(wavs: list[bytes], cut_off_at: float | None = None) -> bytes:
    """Put WAV files together as one standard WAV: 16-bit PCM, mono.

    Args:
        wavs: The files, in order. At least one.
        cut_off_at: Seconds from which one file counts as cut off by the model's limit, if any.

    Returns:
        One WAV file, at the highest sample rate among them.

    Raises:
        CloudUnavailable: One of them isn't audio, holds none, or was cut off.
    """
    try:
        parts = [AudioSegment.from_file(io.BytesIO(wav), format="wav") for wav in wavs]
        whole = parts[0]
        for part in parts[1:]:
            whole = whole.append(part, crossfade=0)
    except (PydubException, OSError, IndexError, ValueError):
        parts = []
    # An AudioSegment with no sound in it is false. One silent gap would lose part of the text.
    if not parts or not all(parts):
        raise CloudUnavailable("HailIQ sent back audio VoiceWrightIQ can't read")
    if cut_off_at is not None and any(part.duration_seconds >= cut_off_at for part in parts):
        raise CloudUnavailable(
            "a line took longer to say than the cloud model allows, so its end was cut off; "
            "split it into shorter sentences, or raise the preset's cfg"
        )
    buffer = io.BytesIO()
    whole.set_channels(1).set_sample_width(2).export(buffer, format="wav")
    return buffer.getvalue()


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse to follow a redirect: urllib would hand the key to wherever it points."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Follow nothing, which makes urllib raise the redirect as an HTTPError.

        Args:
            req: The request that was redirected.
            fp: The reply.
            code: Its status.
            msg: Its reason.
            headers: Its headers.
            newurl: Where it points.

        Returns:
            None, always.
        """
        return None


class HailIQClient:
    """The real client. Asks for the address and key on each call, so a key added to the config
    file works without a restart."""

    def __init__(self, settings: Callable[[], tuple[str, str]], key_hint: str):
        """Remember where to find the settings; nothing is sent yet.

        Args:
            settings: Gives HailIQ's base URL, empty when it can't be known, and VoiceWrightIQ's
                key, empty when there is none.
            key_hint: Where the user can change the key, for messages.
        """
        self._settings = settings
        self._key_hint = key_hint
        self._opener = urllib.request.build_opener(_NoRedirects)

    def is_set_up(self) -> bool:
        """Tell whether there is a HailIQ key. See Cloud.is_set_up.

        Returns:
            Whether there is one.
        """
        return bool(self._settings()[1])

    def missing(self) -> dict[str, str]:
        """Ask HailIQ which cloud engines have models behind them. See Cloud.missing.

        Returns:
            Why an engine can't be used now, by engine.
        """
        try:
            body, _ = self._send("GET", "/models", timeout=LIST_TIMEOUT)
            reply = json.loads(body)
            listed = reply["data"]
            # A HailIQ from before it said so leaves this out; its refusal is shown then.
            paid_allowed = reply.get("paid_allowed", True)
            found = {(m["kind"], m["id"]): m["models"] for m in listed}
            offered = {
                engine: all(
                    any(
                        model["tier"] == engine
                        and (route.privacy == "open" or model["data"] == route.privacy)
                        for model in found.get((kind, alias), [])
                    )
                    for kind, alias in ALIASES.items()
                )
                for engine, route in ROUTES.items()
            }
        except CloudUnavailable as error:
            return dict.fromkeys(ROUTES, str(error))
        except (ValueError, KeyError, TypeError, AttributeError):
            return dict.fromkeys(ROUTES, "HailIQ sent a reply VoiceWrightIQ can't read")
        missing = {
            engine: f"HailIQ has no {engine} model for designing and speaking Voices"
            for engine, there in offered.items()
            if not there
        }
        if not paid_allowed:
            missing.setdefault(PAID, "HailIQ doesn't allow paid models for VoiceWrightIQ's key")
        return missing

    def design(self, route: Route, description: str, text: str) -> CloudAudio:
        """Make a clip of a voice from its description. See Cloud.design.

        Args:
            route: Where the request may go.
            description: What the voice sounds like.
            text: What the clip says.

        Returns:
            The clip.

        Raises:
            CloudUnavailable: HailIQ couldn't do it.
        """
        body = {
            "model": DESIGN_ALIAS,
            "description": description,
            "input": text,
            "response_format": "wav",
            "mode": route.mode,
            "privacy": route.privacy,
        }
        return self._audio(
            "/audio/voices/design", json.dumps(body).encode("utf-8"), "application/json"
        )

    def clone(
        self, route: Route, text: str, reference: bytes, exaggeration: float, cfg: float
    ) -> CloudAudio:
        """Speak in the voice of a clip. See Cloud.clone.

        Args:
            route: Where the request may go.
            text: What to say.
            reference: The Reference clip, a WAV file.
            exaggeration: How expressive the reading is.
            cfg: How closely it keeps to the clip's pace.

        Returns:
            The speech.

        Raises:
            CloudUnavailable: HailIQ couldn't do it.
        """
        fields = {
            "model": CLONE_ALIAS,
            "input": text,
            "exaggeration": str(exaggeration),
            "cfg": str(cfg),
            "response_format": "wav",
            "mode": route.mode,
            "privacy": route.privacy,
        }
        return self._audio("/audio/speech/clone", *form_body(fields, reference))

    def _audio(self, path: str, body: bytes, content_type: str) -> CloudAudio:
        """Send a request whose answer is audio.

        Args:
            path: Endpoint under HailIQ's base URL.
            body: Request body.
            content_type: Its media type.

        Returns:
            The audio and the model that made it.

        Raises:
            CloudUnavailable: HailIQ couldn't do it.
        """
        wav, headers = self._send("POST", path, body, content_type)
        return CloudAudio(wav, headers.get("X-HailIQ-Model"))

    def _send(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        content_type: str | None = None,
        timeout: float = TIMEOUT,
    ):
        """Make one call to HailIQ.

        Args:
            method: HTTP method.
            path: Endpoint under HailIQ's base URL.
            body: Request body, if any.
            content_type: Its media type.
            timeout: Seconds to wait for the connection, and for each part of the answer.

        Returns:
            The answer's body and headers.

        Raises:
            CloudUnavailable: There is no key, HailIQ couldn't be reached, or it refused.
        """
        url, key = self._settings()
        if not key:
            raise CloudUnavailable(
                f"the cloud engines need a HailIQ key; put one in {self._key_hint}"
            )
        if not url:
            raise CloudUnavailable(
                "VoiceWrightIQ's config file has a mistake in it, so HailIQ's address is unknown"
            )
        # Checked here because the error for a bad header would quote the key.
        if not re.fullmatch(r"[!-~]+", key):
            raise CloudUnavailable(
                f"the HailIQ key contains a character no key has; check {self._key_hint}"
            )
        headers = {"Authorization": f"Bearer {key}"}
        if content_type:
            headers["Content-Type"] = content_type
        try:
            request = urllib.request.Request(
                f"{url.rstrip('/')}{path}", data=body, headers=headers, method=method
            )
            with self._opener.open(request, timeout=timeout) as response:
                reply = response.read(MAX_REPLY + 1)
                if len(reply) > MAX_REPLY:
                    raise CloudUnavailable("HailIQ sent back far more audio than was asked for")
                return reply, response.headers
        except urllib.error.HTTPError as error:
            with error:
                raise CloudUnavailable(self._refusal(error)) from None
        except ValueError:
            raise CloudUnavailable(f"HailIQ's address {url} can't be used; check it") from None
        except (OSError, http.client.HTTPException) as error:
            why = getattr(error, "reason", None) or error or type(error).__name__
            raise CloudUnavailable(
                f"can't reach HailIQ at {url} ({why}); check that it's running and that this Mac "
                "is on its network"
            ) from None

    def _refusal(self, error: urllib.error.HTTPError) -> str:
        """Say in plain words why HailIQ refused.

        Args:
            error: HailIQ's error answer.

        Returns:
            One sentence without its full stop.
        """
        if error.code == 401:
            return f"HailIQ refused VoiceWrightIQ's key; check {self._key_hint}"
        try:
            said = str(json.loads(error.read(64 * 1024))["error"]["message"]).strip().rstrip(".")
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            said = ""
        return f"HailIQ said: {said}" if said else f"HailIQ answered with HTTP {error.code}"


def form_body(fields: dict[str, str], reference: bytes) -> tuple[bytes, str]:
    """Write a multipart form with text fields and one WAV file named `reference`.

    Args:
        fields: Text fields. The names are VoiceWrightIQ's own, so they need no escaping.
        reference: The WAV file.

    Returns:
        The body and its media type.
    """
    # Random, so nothing in the text or the audio can be mistaken for the end of a field.
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="reference"; '
        'filename="reference.wav"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
    )
    parts += [reference, f"\r\n--{boundary}--\r\n".encode()]
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"
