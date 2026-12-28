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
    design_voice(vw)
    expect(vw.locator("#engine")).to_be_hidden()
    assert live_app.cloud.calls == []


def test_this_mac_is_the_default_and_the_note_says_what_each_engine_sends(vw: Page, live_app):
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


def test_a_cloud_failure_is_shown_and_not_redone_on_this_mac(vw: Page, live_app):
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
    with_cloud(vw, live_app)
    for name, shown in (("sounds", False), ("scripts", True), ("convert", False), ("voices", True)):
        area(vw, name)
        expect(vw.locator("#engine")).to_be_visible(visible=shown)


def test_the_picker_fits_a_phone(vw: Page, live_app):
    vw.set_viewport_size({"width": 390, "height": 800})
    with_cloud(vw, live_app)
    pick(vw, "paid")
    assert vw.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
