"""The real page in a phone-sized browser. Needs `npm run build` in web/ and a system Chromium."""

import os
import re
import shutil
import threading
import time

import pytest
import uvicorn
from playwright.sync_api import expect, sync_playwright

from immich_asr import config
from immich_asr.service import Service
from immich_asr.transcribe import Cue, Word
from immich_asr.web import WEB_BUILD, create_app
from tests.fake_immich import KEY, FakeImmich
from tests.test_app import Cleaning, cleans, voices, work
from tests.test_immich_asr import make_video

SHOTS = os.environ.get("SHOTS")  # a folder, to look at the result
CHROMIUM = shutil.which("chromium")
pytestmark = pytest.mark.skipif(not CHROMIUM or not (WEB_BUILD / "index.html").exists(), reason="needs Chromium and web/build")

# A busy host can take seconds over what is normally instant.
PATIENCE = 20_000
expect.set_options(timeout=PATIENCE)


def cue(text: str, start: float, unsure: str = "") -> Cue:
    return Cue(tuple(Word(w, start + n * 0.4, start + n * 0.4 + 0.3, 0.2 if w == unsure else 1) for n, w in enumerate(text.split())))


CUES = [cue("Okay, are we recording?", 1), cue("Brain your jacket, please.", 5, "Brain"), cue("We walk to the lake.", 9),
        *(cue(f"Line number {n} here.", 12 + 2 * n) for n in range(8))]


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch(executable_path=CHROMIUM, args=["--no-sandbox", "--disable-gpu", "--autoplay-policy=no-user-gesture-required"])
        yield b
        b.close()


@pytest.fixture(scope="module")
def clip(tmp_path_factory):
    path = tmp_path_factory.mktemp("clip") / "clip.mp4"
    make_video(path, seconds=30, codec="libx264")
    return path.read_bytes()


@pytest.fixture
def site(tmp_path, clip):
    """(url, service, fake): two transcribed videos, no background loop."""
    fake = FakeImmich()
    fake.add("beach.mp4", clip, duration=30, taken="2024-07-02T00:00:00Z")
    fake.add("party.mp4", clip, duration=30, taken="2024-07-01T00:00:00Z")
    env = {"DATA_DIR": str(tmp_path), "IMMICH_API_KEY": KEY, "IMMICH_URL": "http://immich", "APP_PASSWORD": "open sesame"}
    svc = Service(config.load(env), client=fake.client())
    svc._scan()
    work(svc, CUES)
    server = uvicorn.Server(uvicorn.Config(create_app(svc=svc, background=False), port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}", svc, fake
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def page(browser, site):
    context = browser.new_context(viewport={"width": 390, "height": 844}, has_touch=True)
    page = context.new_page()
    page.set_default_timeout(PATIENCE)
    problems = []
    page.on("pageerror", lambda e: problems.append(str(e)))
    assert context.request.post(f"{site[0]}/api/login", data={"password": "open sesame"}).ok
    page.goto(site[0])
    expect(page.get_by_role("tab", name="To review 2")).to_be_visible()
    yield page
    context.close()
    assert problems == []


def open_video(page, name="beach.mp4"):
    page.get_by_role("link", name=name).click()
    expect(page.locator("[data-line]")).to_have_count(len(CUES))


def texts(svc, name="beach.mp4") -> list[str]:
    with svc.store.tx() as c:
        video = c.execute("SELECT id FROM videos WHERE file_name = ?", (name,)).fetchone()["id"]
    return [c["text"] for c in svc.store.cues(video)]


def saved(page):
    expect(page.locator("header [role=status]")).to_have_text("Saved")


def test_login_form(page, site):
    page.get_by_role("link", name="Settings").click()
    page.get_by_role("button", name="Log out").click()
    page.get_by_label("Password").fill("wrong")
    page.get_by_role("button", name="Log in").click()
    expect(page.get_by_text("Wrong password")).to_be_visible()
    page.get_by_label("Password").fill("open sesame")
    page.get_by_role("button", name="Log in").click()
    expect(page.get_by_role("tab", name="To review 2")).to_be_visible()


def test_tapping_a_line_plays_it(page):
    open_video(page)
    expect(page.locator(".unsure")).to_have_text("Brain")
    page.locator("[data-line='2'] .words").click()
    page.wait_for_function("document.querySelector('video').currentTime > 9.1")
    expect(page.locator(".line.active")).to_contain_text("lake")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390


def test_editing_saves_by_itself(page, site):
    open_video(page)
    page.get_by_role("button", name="Edit line at 0:05").click()
    page.locator("textarea").fill("Bring your jacket, please.")
    page.wait_for_timeout(1000)  # saved while still typing
    expect(page.locator("header [role=status]")).to_have_text("Saved")
    assert texts(site[1])[1] == "Bring your jacket, please."
    page.locator("textarea").press("Enter")
    expect(page.locator(".unsure")).to_have_count(0)
    page.reload()
    expect(page.locator("[data-line='1']")).to_contain_text("Bring your jacket")
    assert site[1].store.counts()["in_progress"] == 1


def test_split_join_delete_and_undo(page, site):
    svc = site[1]
    open_video(page)
    page.get_by_role("button", name="Edit line at 0:05").click()
    page.locator("textarea").evaluate("e => e.setSelectionRange(11, 11)")
    page.get_by_role("button", name="Split").click()
    saved(page)
    assert texts(svc)[1:3] == ["Brain your", "jacket, please."]
    page.get_by_role("button", name="Edit line at 0:05").first.click()
    page.get_by_role("button", name="Join next").click()
    saved(page)
    assert texts(svc)[1] == "Brain your jacket, please."
    page.get_by_role("button", name="Edit line at 0:05").first.click()
    page.get_by_role("button", name="Delete", exact=True).click()
    saved(page)
    assert len(texts(svc)) == len(CUES) - 1
    page.get_by_role("button", name="Undo").click()
    saved(page)
    assert texts(svc) == [c.text for c in CUES]


def test_add_a_line_and_cancel_one(page, site):
    open_video(page)
    page.locator("video").evaluate("v => { v.currentTime = 7 }")
    page.get_by_role("button", name="Add line").click()
    page.locator("textarea").press("Escape")
    expect(page.locator("[data-line]")).to_have_count(len(CUES))
    page.get_by_role("button", name="Add line").click()
    page.locator("textarea").fill("(laughing)")
    page.get_by_role("button", name="OK", exact=True).click()
    saved(page)
    assert texts(site[1])[2] == "(laughing)"


def test_leaving_right_after_typing_keeps_the_edit(page, site):
    open_video(page)
    page.get_by_role("button", name="Edit line at 0:05").click()
    page.locator("textarea").fill("Bring it.")
    page.get_by_label("Back to the list").click()
    expect(page.get_by_role("tab", name="In progress")).to_be_visible()
    page.wait_for_timeout(300)
    assert texts(site[1])[1] == "Bring it."


def test_a_change_from_elsewhere_is_not_overwritten(page, site):
    svc = site[1]
    open_video(page)
    video = page.url.split("/")[-1]
    svc.store.save(video, [{"start": 1, "end": 2, "text": "Other phone", "words": []}], svc.store.video(video)["version"])
    page.get_by_role("button", name="Edit line at 0:05").click()
    page.locator("textarea").fill("Mine")
    page.locator("textarea").press("Enter")
    page.get_by_role("button", name="Load the latest").click()
    expect(page.locator("[data-line]")).to_have_count(1)
    assert texts(svc) == ["Other phone"]


def test_done_goes_to_the_next_video(page, site):
    open_video(page)
    page.get_by_role("button", name="Done").click()
    expect(page.get_by_role("heading", name="party.mp4")).to_be_visible()
    expect(page.locator("[data-line]")).to_have_count(len(CUES))
    page.get_by_role("button", name="Done").click()
    expect(page.get_by_text("Nothing to review.")).to_be_visible()
    assert site[1].store.counts()["done"] == 2


def test_search_opens_the_moment(page):
    page.get_by_role("link", name="Search").click()
    page.get_by_label("Search what was said").fill("jackets")
    page.get_by_role("link", name=re.compile("0:05")).first.click()
    page.wait_for_function("Math.abs(document.querySelector('video')?.currentTime - 5) < 0.1")
    page.go_back()
    expect(page.locator("mark").first).to_have_text("jacket")


def test_tags_from_settings_to_immich(page, site):
    _, svc, fake = site
    page.get_by_role("link", name="Settings").click()
    page.get_by_label("Proofread", exact=True).fill("Transcript/Checked")
    page.get_by_text("Dry run", exact=True).click()
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_text("Would change: 2 videos")).to_be_visible()
    expect(page.get_by_label("Proofread", exact=True)).to_have_value("transcript/checked")
    assert fake.writes == []
    page.get_by_text("On", exact=True).click()
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_text("About to change: 2 videos")).to_be_visible()
    svc._sync_tags()

    assert fake.tags_on(next(iter(fake.videos))) == {"transcript/to review"}


def test_pick_create_and_remove_tags(page, site):
    fake = site[2]
    for name in ("Grandma", "dog", "lake/summer", *(f"place/{n}" for n in range(60))):
        fake.make_tag(name)
    open_video(page)
    page.get_by_role("button", name="Tags").click()
    panel = page.get_by_role("region", name="Tags")
    expect(panel.get_by_text("No tags on this video yet.")).to_be_visible()
    panel.get_by_role("button", name="dog").click()
    expect(panel.locator(".tag")).to_have_count(1)
    find = panel.get_by_label("Find or create a tag")
    find.fill("grandma")  # exists, in other capitals: used as it is, not created again
    expect(panel.get_by_role("button", name="Create")).to_have_count(0)
    find.press("Enter")
    expect(panel.locator(".tag")).to_have_count(2)
    find.fill("Lake House")
    panel.get_by_role("button", name="Create “lake house”").click()
    expect(panel.locator(".tag")).to_have_count(3)
    beach = next(i for i, v in fake.videos.items() if v["originalFileName"] == "beach.mp4")
    assert fake.tags_on(beach) == {"dog", "Grandma", "lake house"}
    panel.get_by_role("button", name="Remove dog").click()
    expect(panel.locator(".tag")).to_have_count(2)
    expect(panel.locator(".choices button").first).to_have_text("dog")  # just used, so first again
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/tags.png")


def test_parent_tag_limits_the_picker(page, site):
    fake = site[2]
    for name in ("dog", "video/trip"):
        fake.make_tag(name)
    fake.on.add((fake.tag_ids["dog"], next(iter(fake.videos))))  # outside the parent: not shown
    page.get_by_role("link", name="Settings").click()
    page.get_by_label("Parent tag").fill("Video")
    page.get_by_role("button", name="Save", exact=True).click()
    expect(page.get_by_label("Parent tag")).to_have_value("video")
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/parent.png")
    page.get_by_role("link", name="Transcripts").click()
    open_video(page)
    page.get_by_role("button", name="Tags").click()
    expect(page.locator(".choices button")).to_have_text(["trip"])
    page.get_by_label("Find or create a tag").fill("dog")
    page.get_by_role("button", name="Create “dog”").click()
    expect(page.locator(".tag")).to_have_text(["dog×"])
    assert "video/dog" in fake.tag_ids


def cues_of(svc, name="beach.mp4") -> list[dict]:
    with svc.store.tx() as c:
        return svc.store.cues(c.execute("SELECT id FROM videos WHERE file_name = ?", (name,)).fetchone()["id"])


def test_scrubber_and_rewind(page):
    open_video(page)
    scrubber = page.get_by_label("Position")
    page.wait_for_function("document.querySelector('video').readyState >= 1")
    scrubber.fill("20")
    page.wait_for_function("document.querySelector('video').currentTime === 20")
    page.get_by_role("button", name="−2 s").click()
    page.wait_for_function("document.querySelector('video').currentTime === 18")
    expect(scrubber).to_have_value("18")
    expect(page.get_by_text("0:18.0 / 0:30")).to_be_visible()
    page.get_by_role("button", name="Play").click()  # it moves along by itself
    page.wait_for_function("document.querySelector('input[type=range]').value > 18.5")


def test_adjust_line_times(page, site):
    svc = site[1]
    open_video(page)
    page.wait_for_function("document.querySelector('video').readyState >= 1")
    page.get_by_role("button", name="Edit line at 0:05").click()
    page.locator("textarea").fill("Bring your jacket, please.")
    page.get_by_role("button", name="Start a tenth earlier").click()
    expect(page.locator("output").first).to_have_text("0:04.90")
    page.get_by_role("button", name="End a tenth later").click()
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/times.png")
    saved(page)
    line = cues_of(svc)[1]
    assert (line["start"], line["end"], line["text"]) == (4.9, 6.6, "Bring your jacket, please.")
    page.locator("textarea").fill("Bring a jacket, please.")  # typing after keeps the new times
    page.get_by_label("Position").fill("4.25")
    page.get_by_role("button", name="Start where the video is now").click()
    earlier = page.get_by_role("button", name="Start a tenth earlier")
    earlier.click(delay=5000)  # held down: keeps going, but can't pass the line before it, which starts at 1
    expect(page.locator("output").first).to_have_text("0:01.00")
    page.get_by_role("button", name="OK", exact=True).click()
    saved(page)
    line = cues_of(svc)[1]
    assert (line["start"], line["end"], line["text"]) == (1, 6.6, "Bring a jacket, please.")
    page.get_by_role("button", name="Undo").click()  # the whole edit is one step
    saved(page)
    assert cues_of(svc) == [c.compact() for c in CUES]


def test_undo_takes_back_an_added_line(page, site):
    open_video(page)
    page.get_by_role("button", name="Add line").click()
    page.locator("textarea").fill("New")
    page.get_by_role("button", name="OK", exact=True).click()
    expect(page.locator("[data-line]")).to_have_count(len(CUES) + 1)
    page.get_by_role("button", name="Undo").click()
    expect(page.locator("[data-line]")).to_have_count(len(CUES))
    saved(page)
    assert texts(site[1]) == [c.text for c in CUES]


def test_bin_deletes_a_line_and_undo_restores_it(page, site):
    open_video(page)
    page.get_by_role("button", name="Delete line at 0:05").click()
    saved(page)
    assert texts(site[1])[1] == "We walk to the lake."
    page.get_by_role("button", name="Undo").click()
    saved(page)
    assert texts(site[1]) == [c.text for c in CUES]


def test_an_open_empty_line_does_not_shift_the_one_you_tap(page, site):
    open_video(page)
    page.locator("video").evaluate("v => { v.currentTime = 7 }")
    page.get_by_role("button", name="Add line").click()
    expect(page.locator("textarea")).to_be_visible()
    page.get_by_role("button", name="Delete line at 0:01").click()  # above the empty line
    saved(page)
    assert texts(site[1]) == [c.text for c in CUES[1:]]
    page.locator("video").evaluate("v => { v.currentTime = 7 }")
    page.get_by_role("button", name="Add line").click()
    page.get_by_role("button", name="Delete line at 0:09").click()  # below it
    saved(page)
    assert texts(site[1]) == [CUES[1].text, *(c.text for c in CUES[3:])]


# ---- speakers and the list -----------------------------------------------------


def test_naming_speakers(page, site):
    _, svc, fake = site
    beach = next(i for i, v in fake.videos.items() if v["originalFileName"] == "beach.mp4")
    fake.videos[beach]["people"] = [{"name": "Grandma"}, {"name": "Tom"}]
    voices(svc, lambda n: 1 if n in (0, 2, 5) else 2)
    open_video(page)
    whos = page.locator(".who")
    expect(whos).to_have_text(["Speaker 1", "Speaker 2", "Speaker 1", "Speaker 2", "Speaker 1", "Speaker 2"])
    whos.first.click()
    panel = page.get_by_role("region", name="Speaker")
    expect(panel.get_by_role("radio", name="All Speaker 1 lines")).to_be_checked()
    panel.get_by_role("button", name="Grandma").click()
    expect(whos).to_have_text(["Grandma", "Speaker 2", "Grandma", "Speaker 2", "Grandma", "Speaker 2"])
    if SHOTS:
        whos.nth(1).click()
        expect(panel.get_by_role("button", name="Tom")).to_be_visible()
        page.screenshot(path=f"{SHOTS}/speaker.png")
        whos.nth(1).click()
    # One line was someone else, who isn't in Immich.
    whos.nth(2).click()
    panel.get_by_label("Name").fill("Uncle Bo")
    panel.get_by_label("Name").press("Enter")
    expect(whos.nth(2)).to_have_text("Uncle Bo")
    saved(page)
    assert [c["speaker"] for c in svc.store.cues(beach)][:4] == ["Grandma", "Speaker 2", "Uncle Bo", "Speaker 2"]
    page.get_by_role("button", name="Undo").click()
    expect(whos.nth(2)).to_have_text("Grandma")
    saved(page)

    page.get_by_label("Back to the list").click()
    page.get_by_role("link", name="Search").click()
    page.get_by_label("Said by").select_option("Grandma")
    expect(page.locator("li")).to_have_count(3)


def test_naming_by_hand_from_here_on(page, site):
    svc = site[1]
    open_video(page)
    page.get_by_role("button", name="Speaker: none").click()
    page.get_by_label("Name").fill("Tom")
    page.get_by_role("button", name="Use “Tom”").click()
    expect(page.locator(".who")).to_have_text(["Tom"])
    page.get_by_role("button", name="Edit line at 0:09").click()  # and in the middle, while editing
    page.locator("textarea").fill("We run to the lake.")
    page.get_by_role("button", name="Tom", exact=True).click()
    page.get_by_role("radio", name="From here on").click()
    page.get_by_label("Name").fill("Ann")
    page.get_by_label("Name").press("Enter")
    page.get_by_role("button", name="OK", exact=True).click()
    saved(page)
    expect(page.locator(".who")).to_have_text(["Tom", "Ann"])
    assert texts(svc)[2] == "We run to the lake."


def test_speakers_appear_when_found(page, site):
    svc = site[1]
    open_video(page)
    expect(page.get_by_text("Finding speakers.")).to_be_visible()
    voices(svc)
    expect(page.locator(".who").first).to_have_text("Speaker 1")
    page.on("dialog", lambda d: d.accept("1"))
    page.get_by_label("More").click()
    page.get_by_role("button", name="Find speakers again").click()
    expect(page.get_by_text("Finding speakers.")).to_be_visible()
    voices(svc)
    expect(page.locator(".who")).to_have_text(["Speaker 1"])


def test_long_list_keeps_its_place(page, site):
    _, svc, fake = site
    for n in range(148):
        fake.add(f"clip{n:03d}.mp4", taken=f"2023-{n // 13 + 1:02d}-{n % 13 + 1:02d}T10:00:00Z")
    svc._scan()
    with svc.store.tx(write=True) as c:
        c.execute("UPDATE videos SET state = 'ready'")
    page.reload()
    rows = page.locator(".item")
    expect(rows).to_have_count(50)
    for wanted in (100, 150):
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        expect(rows).to_have_count(wanted)
    page.evaluate("window.scrollTo(0, 6000)")
    page.wait_for_timeout(11000)  # past the regular status update, which used to reset the list
    expect(rows).to_have_count(150)
    assert page.evaluate("window.scrollY") == 6000
    page.locator(".item a").nth(100).click()  # Playwright may scroll a little to reach it
    page.get_by_label("Back to the list").click()
    expect(rows).to_have_count(150)
    assert page.evaluate("window.scrollY") > 4000

    page.get_by_role("button", name="Order: newest first").click()
    expect(rows.first).to_contain_text("clip000.mp4")
    expect(page.locator("h2").first).to_have_text("January 2023")
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/order.png")
    page.reload()
    expect(rows.first).to_contain_text("Jan 1, 2023")


def test_changing_the_sound_keeps_the_place(page, site, tmp_path):
    _, svc, fake = site
    cleans(svc, fake, tmp_path)
    open_video(page)
    page.get_by_role("button", name="Speed 1").click()
    page.locator("[data-line='2'] .words").click()
    page.wait_for_function("document.querySelector('video').currentTime > 9.1")
    page.get_by_role("radio", name="Less noise").click()
    expect(page.get_by_text("Preparing…")).to_be_visible()
    expect(page.get_by_role("radio", name="Less noise")).to_be_checked()
    page.wait_for_function("""() => { const v = document.querySelector('video');
        return v.src.includes('sound=denoise') && v.currentTime > 9.1 && v.currentTime < 25 && !v.paused && v.playbackRate === 1.25 }""")
    if SHOTS:
        page.screenshot(path=f"{SHOTS}/sound.png")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.get_by_role("button", name="Pause").click()
    page.get_by_role("radio", name="Original").click()
    page.wait_for_function("""() => { const v = document.querySelector('video');
        return !v.src.includes('sound') && v.currentTime > 9.1 && v.paused }""")

    svc._start_cleanup = lambda *_: Cleaning(lambda: None)
    page.get_by_role("radio", name="Even volume").click()
    expect(page.get_by_text("Couldn't change the sound: RuntimeError: no luck")).to_be_visible()
    expect(page.get_by_role("radio", name="Original")).to_be_checked()
