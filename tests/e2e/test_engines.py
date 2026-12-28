"""The engine picker in the browser: offered only with HailIQ, never switching by itself."""

import re

from playwright.sync_api import Page, expect

from e2e.helpers import area, design_voice, save_voice
from voicewright.hailiq import CloudUnavailable


def pick(page: Page, engine: str) -> None:
    """Choose an engine in the header.

    Args:
        page: The page.
        engine: "local", "free" or "paid".
    """
    page.locator("#engine-choice").select_option(engine)


def with_cloud(page: Page, live_app, **unusable: str) -> None:
    """Give the app a HailIQ key and reload the page.

    Args:
        page: The page.
        live_app: The running app.
        **unusable: Why an engine can't be used, by engine.
    """
    live_app.cloud.set_up, live_app.cloud.unusable = True, unusable
    page.reload()
    expect(page.locator("#engine-choice option")).to_have_count(3)


def test_without_hailiq_there_is_no_picker(vw: Page, live_app):
    """Without a key the page looks and works as before."""
    design_voice(vw)
    expect(vw.locator("#engine")).to_be_hidden()
    assert live_app.cloud.calls == []


def test_this_mac_is_the_default_and_the_note_says_what_each_engine_sends(vw: Page, live_app):
    """The user sees where the text goes before anything is sent."""
    with_cloud(vw, live_app)
    expect(vw.locator("#engine-choice")).to_have_value("local")
    expect(vw.locator("#engine-note")).to_contain_text("nothing leaves this Mac")
    design_voice(vw)
    assert live_app.cloud.calls == []

    pick(vw, "free")
    expect(vw.locator("#engine-note")).to_contain_text("may keep or train")
    pick(vw, "paid")
    expect(vw.locator("#engine-note")).to_contain_text("paid credits")
    expect(vw.locator("#local-note")).to_contain_text("Paid cloud is on")


def test_design_and_generate_in_the_cloud(vw: Page, live_app):
    """The whole flow runs on the picked engine, and the Outputs say so."""
    with_cloud(vw, live_app)
    pick(vw, "paid")
    save_voice(vw)
    area(vw, "scripts")
    vw.locator("#script-text").fill("Hello there. [angry] Get out!")
    vw.locator("#script-generate").click()

    output = vw.locator("#outputs .card")
    expect(output).to_contain_text("Paid cloud")
    assert live_app.fakes.calls == [], "nothing was made on this Mac"
    output.get_by_role("button", name="Save").click()
    expect(vw.locator("#saved .card")).to_contain_text("Paid cloud")


def test_the_choice_survives_a_reload_until_it_cant_be_used(vw: Page, live_app):
    """The page remembers the pick, but never turns the cloud back on while open."""
    with_cloud(vw, live_app)
    pick(vw, "paid")
    vw.reload()
    expect(vw.locator("#engine-choice")).to_have_value("paid")

    with_cloud(vw, live_app, paid="HailIQ has no paid model")
    expect(vw.locator("#engine-choice")).to_have_value("local")
    expect(vw.locator('#engine-choice option[value="paid"]')).to_be_disabled()
    expect(vw.locator('#engine-choice option[value="paid"]')).to_have_text(
        "Paid cloud (not available)"
    )
    expect(vw.locator("#engine-note")).to_have_attribute("title", re.compile("no paid model"))

    live_app.cloud.unusable = {}
    vw.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(vw.locator('#engine-choice option[value="paid"]')).to_be_enabled()
    # It can be picked again, but the open page doesn't go back to the cloud by itself.
    expect(vw.locator("#engine-choice")).to_have_value("local")


def test_a_cloud_failure_is_shown_and_not_redone_on_this_mac(vw: Page, live_app):
    """The error shows by the button, and the pick stays."""
    with_cloud(vw, live_app)
    pick(vw, "paid")
    live_app.cloud.fail = CloudUnavailable("HailIQ said: monthly cap reached")
    vw.locator("#design-description").fill("A calm voice.")
    vw.get_by_role("button", name="Design", exact=True).click()

    expect(vw.locator('[data-error-for="design"]')).to_have_text(
        "The voice design job stopped: HailIQ said: monthly cap reached."
    )
    expect(vw.locator("#engine-choice")).to_have_value("paid")
    assert live_app.fakes.calls == []


def test_the_picker_shows_only_where_an_engine_is_used(vw: Page, live_app):
    """Sounds and Convert never use an engine."""
    with_cloud(vw, live_app)
    for name, shown in (("sounds", False), ("scripts", True), ("convert", False), ("voices", True)):
        area(vw, name)
        expect(vw.locator("#engine")).to_be_visible(visible=shown)


def test_the_picker_fits_a_phone(vw: Page, live_app):
    """The picker doesn't make a narrow page scroll sideways."""
    vw.set_viewport_size({"width": 390, "height": 800})
    with_cloud(vw, live_app)
    pick(vw, "paid")
    assert vw.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_retuning_a_saved_voice_uses_the_picked_engine_and_shows_its_limit(vw: Page, live_app):
    """Editing sends the pick too, and a value the cloud can't speak is explained in place."""
    with_cloud(vw, live_app)
    card = save_voice(vw)
    here = len(live_app.fakes.calls)
    pick(vw, "paid")
    if card.get_attribute("open") is None:
        card.locator("summary").first.click()
    angry = card.locator(".preset").filter(has=vw.locator("strong", has_text=re.compile("^angry$")))
    slider = angry.locator('input[type="range"]').first
    slider.fill("0.9")
    angry.get_by_role("button", name="Hear these values").click()
    expect(card.locator(".pending")).to_contain_text("New values for angry: exaggeration 0.9")
    assert [c.model for c in live_app.cloud.calls] == ["clone"]

    slider.fill("1.5")
    angry.get_by_role("button", name="Hear these values").click()
    expect(card).to_contain_text("The cloud engines take exaggeration up to 1")
    assert len(live_app.cloud.calls) == 1 and len(live_app.fakes.calls) == here


def test_reviewing_a_draft_uses_the_picked_engine(vw: Page, live_app):
    """Regenerating one preset of a Draft voice goes to the cloud when that is picked."""
    with_cloud(vw, live_app)
    review = design_voice(vw)
    here = len(live_app.fakes.calls)
    pick(vw, "paid")
    review.get_by_role("button", name="Regenerate", exact=True).first.click()
    expect(review.locator("select").first).to_be_visible()
    assert [c.model for c in live_app.cloud.calls] == ["design"]
    assert len(live_app.fakes.calls) == here
