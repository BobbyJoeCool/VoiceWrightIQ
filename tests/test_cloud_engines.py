"""The cloud engines through the API, on a fake HailIQ: what is sent, when, and what is kept."""

import pytest
from scripts import add_sound, generated_output, saved_voice
from voices import designed_draft, get_draft, run_job, succeeded

from voicewright.hailiq import CloudUnavailable, Route

LOOKS = "A gravelly older man."
FREE = Route("free", "open")
PAID = Route("paid", "no-train")


@pytest.fixture
def on(cloud):
    """A HailIQ with a key and models for both engines.

    Returns:
        The fake.
    """
    cloud.set_up = True
    return cloud


def test_without_a_key_only_this_mac_is_offered(client, cloud):
    """Without a key the cloud is neither offered nor usable."""
    assert [e["id"] for e in client.get("/engines").json()] == ["local"]

    refused = client.post("/voices/design?engine=paid", json={"description": LOOKS})

    assert refused.status_code == 503
    assert "hailiq_key" in refused.json()["detail"]
    assert client.get("/jobs/current").json() is None and client.get("/voices/drafts").json() == []


def test_engines_say_what_they_do_with_the_text_and_why_one_cant_be_used(client, on):
    """The page gets each engine's privacy note and any problem."""
    on.unusable = {"free": "HailIQ has no free model"}

    local, free, paid = client.get("/engines").json()

    assert (local["id"], free["id"], paid["id"]) == ("local", "free", "paid")
    assert "nothing leaves" in local["note"] and "train" in free["note"]
    assert free["problem"] == "HailIQ has no free model"
    assert local["problem"] is None and paid["problem"] is None


def test_nothing_is_sent_unless_the_request_names_a_cloud_engine(client, on):
    """A key alone sends nothing: this Mac stays the default."""
    voice = saved_voice(client)
    output = generated_output(client, voice, "Hello.")

    assert on.calls == []
    assert output["engine"] == "local"


@pytest.mark.parametrize(("engine", "route"), [("free", FREE), ("paid", PAID)])
def test_design_in_the_cloud(client, on, fakes, engine, route):
    """Each engine sends its own route, and every take records what made it."""
    status = run_job(client, f"/voices/design?engine={engine}", {"description": LOOKS})
    draft = get_draft(client, succeeded(status)["draft_id"])

    assert fakes.events == [], "no model is loaded on this Mac"
    assert [c.inputs["route"] for c in on.calls] == [route] * len(draft["emotions"])
    assert on.calls[0].inputs["description"] == LOOKS
    assert on.calls[1].inputs["description"] == f"{LOOKS} Speaking in an angry tone."
    assert draft["missing"] == []
    for take, call in zip(draft["takes"], on.calls, strict=True):
        assert (take["engine"], take["model"]) == (engine, "cloud/design-model")
        assert client.get(take["url"]).content == call.wav


def test_a_cloud_voice_is_saved_like_any_other_and_speaks_on_either_engine(client, on, fakes):
    """A Voice isn't tied to the engine that designed it."""
    draft_id = succeeded(run_job(client, "/voices/design?engine=paid", {"description": LOOKS}))[
        "draft_id"
    ]
    voice = client.post("/voices", json={"draft_id": draft_id, "name": "Cloudy"}).json()
    assert voice["presets"]["angry"]["model"] == "cloud/design-model"
    assert voice["presets"]["angry"]["engine"] == "paid"
    angry = client.get(voice["presets"]["angry"]["clip_url"]).content

    generated_output(client, voice, "[angry] Out!")
    assert fakes.speech_references == [angry], "spoken on this Mac from the cloud's clip"

    body = {"voice_id": voice["id"], "script": "Hello. [angry] Out!"}
    result = succeeded(run_job(client, "/scripts/generate?engine=paid", body))
    neutral, shout = on.calls[-2:]
    assert neutral.inputs["text"] == "Hello." and shout.inputs["text"] == "Out!"
    assert shout.inputs["reference"] == angry and shout.inputs["route"] == PAID
    assert shout.inputs["exaggeration"] == voice["presets"]["angry"]["exaggeration"]
    assert shout.inputs["cfg"] == voice["presets"]["angry"]["cfg"]
    assert len(fakes.calls) == 1, "nothing more was spoken here"

    output = client.get(f"/outputs/{result['output_id']}").json()
    assert output["engine"] == "paid" and output["models"] == ["cloud/clone-model"]
    saved = client.post(f"/outputs/{output['id']}/save").json()
    record = client.get(saved["record_url"]).json()
    assert record["engine"] == "paid" and record["models"] == ["cloud/clone-model"]


def test_every_way_to_make_a_take_can_use_the_cloud(client, on, fakes):
    """No job route quietly ignores the chosen engine."""
    draft = designed_draft(client)
    voice = saved_voice(client)
    here = len(fakes.calls)
    values = {"exaggeration": 0.9, "cfg": 0.2}
    on_draft, on_voice = f"/voices/drafts/{draft['id']}", f"/voices/{voice['id']}"

    for path, body in [
        (f"{on_draft}/presets/angry/regenerate", None),
        (f"{on_draft}/presets/angry/retune", values),
        (f"{on_draft}/redesign", {"description": "A young woman."}),
        (f"{on_voice}/presets", {"name": "smug"}),
        (f"{on_voice}/presets/angry/regenerate", None),
        (f"{on_voice}/presets/angry/retune", values),
    ]:
        before = len(on.calls)
        succeeded(run_job(client, f"{path}?engine=paid", body))
        assert len(on.calls) > before, path

    assert len(fakes.calls) == here
    pending = client.get(on_voice).json()["pending"]
    assert [t["engine"] for t in pending] == ["paid"] * 3


def test_accepting_a_cloud_retune_keeps_what_made_the_clip(client, on):
    """A retune changes values, not the clip, so the clip's origin stays."""
    voice = saved_voice(client)
    path = f"/voices/{voice['id']}/presets/angry/retune?engine=paid"
    take = succeeded(run_job(client, path, {"exaggeration": 0.9, "cfg": 0.2}))["take"]

    accepted = client.post(f"/voices/{voice['id']}/takes/{take}/accept").json()

    assert accepted["presets"]["angry"]["exaggeration"] == 0.9
    assert accepted["presets"]["angry"]["engine"] == "local", "only the preview was the cloud's"


def test_a_cloud_failure_is_reported_and_nothing_else_is_tried(client, on, fakes):
    """A failed cloud job never falls back to another engine."""
    voice = saved_voice(client)
    here = len(fakes.calls)
    on.fail = CloudUnavailable("HailIQ said: monthly cap reached")

    body = {"voice_id": voice["id"], "script": "Hello."}
    status = run_job(client, "/scripts/generate?engine=paid", body)

    assert status["state"] == "failed"
    assert status["error"] == "The script job stopped: HailIQ said: monthly cap reached."
    assert len(fakes.calls) == here and client.get("/outputs").json() == []


def test_a_design_refused_at_the_first_clip_leaves_no_empty_draft(client, on):
    """There would be nothing in it to resume."""
    on.fail = CloudUnavailable("HailIQ refused VoiceWrightIQ's key")

    assert (
        run_job(client, "/voices/design?engine=paid", {"description": LOOKS})["state"] == "failed"
    )

    assert client.get("/voices/drafts").json() == []


def test_values_only_this_mac_can_speak_are_refused_before_anything_is_sent(client, on):
    """Too high an exaggeration costs nothing, and matters only if the Script uses it."""
    voice = saved_voice(client)
    base = f"/voices/{voice['id']}"
    values = {"exaggeration": 1.5, "cfg": 0.2}
    refused = client.post(f"{base}/presets/angry/retune?engine=paid", json=values)
    assert refused.status_code == 409 and "up to 1" in refused.json()["detail"]

    take = succeeded(run_job(client, f"{base}/presets/angry/retune", values))["take"]
    client.post(f"{base}/takes/{take}/accept")
    script = {"voice_id": voice["id"], "script": "Hello. [angry] Out!"}
    refused = client.post("/scripts/generate?engine=paid", json=script)

    assert refused.status_code == 409 and "angry is set to 1.5" in refused.json()["detail"]
    assert on.calls == []
    plain = {"voice_id": voice["id"], "script": "Hello."}
    succeeded(run_job(client, "/scripts/generate?engine=paid", plain))


def test_an_unknown_engine_is_refused(client, on):
    """A typo must not run on some default engine."""
    refused = client.post("/voices/design?engine=else", json={"description": LOOKS})
    assert refused.status_code == 422


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://127.0.0.1:9999"},
        {"Host": "evil.example", "Origin": "http://evil.example"},
        {"Host": "evil.example"},
    ],
)
def test_another_website_cant_start_a_cloud_job(client, on, headers):
    """A page elsewhere can post to a local address; it must not send clips or spend money."""
    voice = saved_voice(client)
    path = f"/voices/{voice['id']}/presets/angry/regenerate?engine=paid"
    assert client.post(path, headers=headers).status_code == 403
    assert on.calls == []


def test_the_page_itself_can_start_a_cloud_job(client, on):
    """The page's own requests carry an Origin that matches the address it was opened at."""
    voice = saved_voice(client)
    path = f"/voices/{voice['id']}/presets/angry/regenerate?engine=paid"
    started = client.post(path, headers={"Origin": "http://127.0.0.1"})
    assert started.status_code == 202


def test_a_script_of_only_sounds_was_not_spoken_in_the_cloud(client, on):
    """Putting sounds together happens on this Mac, whatever engine is picked."""
    voice = saved_voice(client)
    add_sound(client, "boom")
    body = {"voice_id": voice["id"], "script": "{boom}"}
    result = succeeded(run_job(client, "/scripts/generate?engine=paid", body))
    output = client.get(f"/outputs/{result['output_id']}").json()
    assert (output["engine"], output["models"]) == ("local", [])
    assert on.calls == []
