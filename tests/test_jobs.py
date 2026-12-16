import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import main
from automation import app, outreach, scout, sitebuilder, tools
from brain import agent, jobs, llm


def wait_until(check, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.02)
    return False


PLACES = [
    {"name": "Casa Anjuna", "kind": "guest_house", "phone": "+91 98220 11111", "email": "stay@casaanjuna.in",
     "address": "Anjuna, Goa", "stars": "", "rooms": "", "lat": 15.58, "lon": 73.74, "website": "",
     "osm": "https://www.openstreetmap.org/node/1"},
    {"name": "Hotel Sea Breeze", "kind": "hotel", "phone": "0832 227 1234", "email": "",
     "address": "Calangute, Goa", "stars": "3", "rooms": "", "lat": 15.54, "lon": 73.76, "website": "",
     "osm": "https://www.openstreetmap.org/node/2"},
    {"name": "Palm Grove Inn", "kind": "hotel", "phone": "", "email": "", "address": "", "stars": "", "rooms": "",
     "lat": None, "lon": None, "website": "", "osm": "https://www.openstreetmap.org/node/3"},
]

PLAN = json.dumps({"title": "Websites for Goa hotels", "steps": [
    {"kind": "find_places", "args": {"what": "hotel", "area": "Goa", "without_website": True, "limit": 40}},
    {"kind": "build_sites", "args": {"offer": "simple and elegant"}},
    {"kind": "draft_emails", "args": {"offer": "a free sample website"}},
    {"kind": "call_scripts", "args": {"offer": "a free sample website"}},
    {"kind": "publish_sites", "args": {}},
]})


def fake_complete(messages, system_prompt, max_tokens=None, json_mode=False, local_prompt=None):
    if "plan long jobs" in system_prompt:
        return PLAN, True
    if "website copy" in system_prompt:
        return json.dumps({"tagline": "Sea, sand & <calm>", "intro": "A calm stay.", "about": "Family run.",
                           "highlights": [{"title": "Near the beach", "text": "Walk to the sand."}],
                           "cta": "Call us"}), True
    return "Summary.", True


def fake_generate(instruction, max_tokens=None):
    if "email" in instruction:
        return "Subject: A website for you\n\nHello, I made you a sample site: [website link]. Talk soon?"
    return "Opening: Hi, this is Sarthak.\nKey points: ..."


class JobTestCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {"JARVIS_JOBS_DIR": self.folder.name, "JARVIS_JOB_MAX_ITEMS": "10"})
        self.env.start()
        jobs.reset()
        self.heard = []
        jobs.configure(self.heard.append, lambda: False)
        self.patches = [
            patch.object(llm, "complete", side_effect=fake_complete),
            patch.object(llm, "generate_text", side_effect=fake_generate),
            patch.object(scout, "find_places", return_value=([dict(p) for p in PLACES], "Goa, India")),
            patch.object(scout, "find_own_website",
                         side_effect=lambda name, area: "https://palmgrove.example" if name == "Palm Grove Inn" else ""),
            patch.object(jobs.webbrowser, "open"),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        jobs.reset()
        jobs.configure(None, None)
        self.env.stop()
        self.folder.cleanup()

    def run_job(self, goal="find every hotel in Goa without a website, build them a site, email and call them"):
        said = jobs.start(goal)
        job = jobs.find()
        self.assertTrue(wait_until(lambda: job["id"] not in jobs._runners), "job didn't finish")
        return said, job


class PlanTests(JobTestCase):
    def test_steps_are_ordered_checked_capped_and_reported(self):
        steps = jobs.normalise_steps([
            {"kind": "build_sites", "args": {}},
            {"kind": "find_places", "args": {"what": "hotel", "area": "Goa", "without_website": True, "limit": 500}},
            {"kind": "send_everything", "args": {}},
        ])
        self.assertEqual([s["kind"] for s in steps], ["find_places", "check_websites", "build_sites", "report"])
        self.assertEqual(steps[0]["args"]["limit"], 10)
        self.assertEqual([s["agent"] for s in steps], ["Scout", "Scout", "Dev", "Scribe"])
        self.assertTrue(all(s["status"] == "waiting" and s["done"] == [] for s in steps))

    def test_per_place_steps_need_a_search(self):
        with self.assertRaises(jobs.JobError):
            jobs.normalise_steps([{"kind": "draft_emails", "args": {}}])

    def test_fallback_plan_understands_the_hotel_goal(self):
        plan = jobs._fallback_plan("find every hotel in Goa without a website and make them a website and call them")
        kinds = [s["kind"] for s in plan["steps"]]
        self.assertEqual(kinds, ["find_places", "build_sites", "call_scripts"])
        self.assertEqual(plan["steps"][0]["args"]["what"], "hotel")
        self.assertEqual(plan["steps"][0]["args"]["area"], "goa")
        self.assertTrue(plan["steps"][0]["args"]["without_website"])

    def test_planner_failure_uses_fallback(self):
        with patch.object(llm, "complete", return_value=("offline", False)):
            title, steps = jobs.plan("find all cafes in Pune without a website and build them a site")
        self.assertEqual([s["kind"] for s in steps], ["find_places", "check_websites", "build_sites", "report"])


class RunTests(JobTestCase):
    def test_hotel_job_end_to_end(self):
        said, job = self.run_job()
        self.assertIn("Starting job 1", said)
        self.assertEqual(job["status"], "review")
        self.assertTrue(all(s["status"] == "done" for s in job["steps"]), [s["note"] for s in job["steps"]])
        palm = next(i for i in job["items"] if i["name"] == "Palm Grove Inn")
        self.assertIn("already has a website", palm["skip"])
        casa = next(i for i in job["items"] if i["name"] == "Casa Anjuna")
        page = Path(casa["site"]).read_text(encoding="utf-8")
        self.assertIn("Sea, sand &amp; &lt;calm&gt;", page)  # model text is escaped
        self.assertIn("tel:+919822011111", page)
        self.assertNotIn("site", palm)
        kinds = sorted(r["kind"] for r in job["reviews"])
        self.assertEqual(kinds, ["call", "call", "email", "publish", "publish"])  # only Casa has an email
        folder = jobs.job_dir(job)
        self.assertTrue((folder / "index.html").exists())
        self.assertTrue((folder / "report.md").exists())
        self.assertTrue((folder / "calls" / "call-02.html").exists())
        saved = json.loads((folder / "job.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["status"], "review")
        self.assertTrue(wait_until(lambda: self.heard))
        self.assertIn("5 items are waiting for your review", self.heard[-1])

    def test_status_and_review_list(self):
        self.run_job()
        self.assertIn("waiting for your review", jobs.status())
        listing = jobs.list_reviews()
        self.assertIn("1: Email Casa Anjuna", listing)

    def test_second_job_waits_for_the_first(self):
        jobs._runners[99] = threading.Event()
        with self.assertRaises(jobs.JobError):
            jobs.start("find hotels in Goa")

    def test_cancel_stops_after_current_step(self):
        gate = {"go": False}
        original = jobs.HANDLERS["build_sites"]

        def slow(job, step, cancel_event):
            while not gate["go"]:
                time.sleep(0.01)
            return original(job, step, cancel_event)

        with patch.dict(jobs.HANDLERS, {"build_sites": slow}):
            jobs.start("find every hotel in Goa without a website and build them a site")
            job = jobs.find()
            self.assertIn("Stopping job", jobs.cancel())
            gate["go"] = True
            self.assertTrue(wait_until(lambda: job["id"] not in jobs._runners))
        self.assertEqual(job["status"], "cancelled")
        self.assertEqual(job["reviews"], [])

    def test_resume_after_restart(self):
        _, job = self.run_job()
        job["status"] = "running"
        job["steps"][-1]["status"] = "waiting"
        job["reviews"] = []
        jobs._save(job)
        jobs.reset()
        with patch.object(jobs, "_build_sites", side_effect=AssertionError("redone")):
            self.assertEqual(jobs.resume(), 1)
            resumed = jobs.find(1)
            self.assertTrue(wait_until(lambda: 1 not in jobs._runners))
        self.assertEqual(resumed["status"], "done")


class ReviewTests(JobTestCase):
    def review(self, job, kind, name=None):
        for r in job["reviews"]:
            item = jobs._item(job, r)
            if r["kind"] == kind and (name is None or item.get("name") == name):
                return r
        raise AssertionError(kind)

    def test_email_approval_opens_a_draft_and_never_sends(self):
        _, job = self.run_job()
        email = self.review(job, "email")
        with patch.object(tools, "draft_email", return_value="Your email draft is open. Review it.") as draft:
            said = jobs.approve(email["id"])
        draft.assert_called_once()
        self.assertEqual(draft.call_args.kwargs["to"], "stay@casaanjuna.in")
        self.assertIn("draft", said)
        self.assertEqual(email["status"], "approved")
        self.assertIn("already approved", jobs.approve(email["id"]))

    def test_call_approval_opens_call_sheet_when_ai_calls_are_off(self):
        _, job = self.run_job()
        call = self.review(job, "call", "Hotel Sea Breeze")
        said = jobs.approve(call["id"])
        self.assertIn("call sheet", said)
        jobs.webbrowser.open.assert_called()
        self.assertEqual(call["note"], "ready to dial")

    def test_ai_call_needs_typed_confirm(self):
        _, job = self.run_job()
        call = self.review(job, "call", "Hotel Sea Breeze")
        with patch.object(outreach, "calling_configured", return_value=True):
            request = jobs.approve(call["id"])
        self.assertIsInstance(request, app.ConfirmationRequest)
        self.assertIn("Type CONFIRM", request.prompt)
        self.assertEqual(call["status"], "waiting")
        with patch.object(outreach, "place_call", return_value="Calling Hotel Sea Breeze now.") as dial:
            said = tools.run_confirmed(request.payload)
        dial.assert_called_once()
        self.assertEqual(said, "Calling Hotel Sea Breeze now.")
        self.assertEqual(call["status"], "approved")

    def test_publish_needs_token_then_confirm_and_fills_the_link(self):
        _, job = self.run_job()
        publish = self.review(job, "publish", "Casa Anjuna")
        with patch.dict(os.environ, {"NETLIFY_AUTH_TOKEN": ""}):
            self.assertIn("NETLIFY_AUTH_TOKEN", jobs.approve(publish["id"]))
        with patch.dict(os.environ, {"NETLIFY_AUTH_TOKEN": "t"}):
            request = jobs.approve(publish["id"])
        self.assertIsInstance(request, app.ConfirmationRequest)
        with patch.object(outreach, "publish_site", return_value="https://casa.netlify.app"):
            said = tools.run_confirmed(request.payload)
        self.assertIn("https://casa.netlify.app", said)
        email = self.review(job, "email")
        self.assertIn("https://casa.netlify.app", email["body"])

    def test_reject_and_quick_commands(self):
        _, job = self.run_job()
        email = self.review(job, "email")
        self.assertIn("dropped review", jobs.quick_command(f"reject {email['id']}"))
        self.assertEqual(email["status"], "rejected")
        call = self.review(job, "call", "Hotel Sea Breeze")
        self.assertIn("call sheet", jobs.quick_command(f"Approve review #{call['id']}."))
        self.assertIn("no review number", jobs.quick_command("approve 999"))
        self.assertIsNone(jobs.quick_command("approve of my plan"))

    def test_laptop_step_confirmation_becomes_a_review(self):
        confirmation = app.ConfirmationRequest("tool", {"kind": "x"}, "Delete it? Type CONFIRM to proceed or CANCEL.")
        job = {"id": 7, "goal": "g", "title": "t", "items": [], "reviews": [], "notes": [], "steps": []}
        with patch.object(agent, "handle", return_value=confirmation):
            note = jobs._laptop(job, {"args": {"request": "delete old logs"}}, None)
        self.assertIn("review panel", note)
        review = job["reviews"][0]
        jobs._jobs[7] = job
        with patch.object(jobs, "_save"), patch.object(jobs, "_write_gallery"):
            self.assertIs(jobs.approve(review["id"]), confirmation)

    def test_main_quick_path_sets_pending_confirm(self):
        _, job = self.run_job()
        publish = self.review(job, "publish", "Casa Anjuna")
        main._PENDING_ACTION = None
        with patch.dict(os.environ, {"NETLIFY_AUTH_TOKEN": "t"}), patch.object(main.security, "enabled", return_value=False):
            reply, close = main._handle_command(f"approve {publish['id']}")
        self.assertIn("Type CONFIRM", reply)
        self.assertIsNotNone(main._PENDING_ACTION)
        main._PENDING_ACTION = None

    def test_hud_snapshots(self):
        self.run_job()
        snap = jobs.snapshot()
        self.assertEqual(snap[0]["title"], "Websites for Goa hotels")
        self.assertEqual(snap[0]["steps"][0]["agent"], "Scout")
        reviews = jobs.reviews_snapshot()
        self.assertEqual(len(reviews), 5)
        self.assertEqual({r["kind"] for r in reviews}, {"email", "call", "publish"})


class ScoutTests(unittest.TestCase):
    def test_place_tags(self):
        self.assertEqual(scout.place_tags("hotels"), [("tourism", "hotel")])
        self.assertEqual(scout.place_tags("guest houses"), [("tourism", "guest_house")])
        self.assertIsNone(scout.place_tags("yoga studio"))

    def test_build_query_uses_area_or_bbox(self):
        query = scout.build_query("hotel", {"area_id": 3600012345, "bbox": (0, 0, 1, 1)}, 10)
        self.assertIn("area(id:3600012345)", query)
        self.assertIn('nwr["tourism"="hotel"](area.a);', query)
        query = scout.build_query('yoga "studio', {"area_id": None, "bbox": (1, 2, 3, 4)}, 5)
        self.assertIn('nwr["name"~"yoga studio",i](1,2,3,4);', query)

    def test_find_places_filters_websites_and_sorts_contactable_first(self):
        elements = {"elements": [
            {"type": "node", "id": 1, "lat": 1, "lon": 2, "tags": {"name": "A", "tourism": "hotel", "website": "a.com"}},
            {"type": "way", "id": 2, "center": {"lat": 1, "lon": 2}, "tags": {"name": "B", "tourism": "hotel"}},
            {"type": "node", "id": 3, "lat": 1, "lon": 2, "tags": {"name": "C", "tourism": "hotel", "phone": "+91 1; +91 2"}},
            {"type": "node", "id": 4, "lat": 1, "lon": 2, "tags": {"tourism": "hotel"}},
            {"type": "node", "id": 5, "lat": 1, "lon": 2, "tags": {"name": "c", "tourism": "hotel"}},
        ]}
        with patch.object(scout, "geocode", return_value={"name": "Goa, India", "area_id": 1, "bbox": (0, 0, 1, 1)}), \
                patch.object(scout, "_get", return_value=json.dumps(elements)):
            places, area = scout.find_places("hotel", "Goa", without_website=True, limit=5)
        self.assertEqual([p["name"] for p in places], ["C", "B"])
        self.assertEqual(places[0]["phone"], "+91 1")
        self.assertEqual(places[1]["osm"], "https://www.openstreetmap.org/way/2")

    def test_read_page_strips_markup(self):
        page = "<html><head><title>x</title></head><body><script>bad()</script><h1>Hi &amp; bye</h1><p>Text</p></body></html>"
        with patch.object(scout, "_get", return_value=page):
            self.assertEqual(scout.read_page("example.com"), "Hi & bye\nText")

    def test_web_search_and_own_website(self):
        page = (
            '<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.booking.com%2Fseabreeze">'
            'Sea Breeze - Booking</a><a class="result__snippet" href="x">Book now</a>'
            '<a rel="nofollow" class="result__a" href="https://seabreezegoa.com/">Sea Breeze Goa</a>'
            '<a class="result__snippet" href="x">Official</a>')
        with patch.object(scout, "_get", return_value=page):
            results = scout.web_search("sea breeze goa")
            self.assertEqual(results[0]["url"], "https://www.booking.com/seabreeze")
            self.assertEqual(results[1]["snippet"], "Official")
            self.assertEqual(scout.find_own_website("Hotel Sea Breeze", "Goa"), "https://seabreezegoa.com/")


class OutreachTests(unittest.TestCase):
    def test_normalise_phone(self):
        self.assertEqual(outreach.normalise_phone("0832 227 1234"), "+918322271234")
        self.assertEqual(outreach.normalise_phone("+91 98220-11111"), "+919822011111")
        self.assertEqual(outreach.normalise_phone("0044 20 7946 0000"), "+442079460000")
        self.assertEqual(outreach.normalise_phone("12"), "")

    def test_site_zip_drops_the_preview_banner(self):
        with tempfile.TemporaryDirectory() as folder:
            page = Path(folder) / "casa" / "index.html"
            page.parent.mkdir()
            page.write_text(sitebuilder.render(PLACES[0], {"tagline": "t", "intro": "i", "about": "a",
                                                           "highlights": [], "cta": "c"}, "Not live yet."), encoding="utf-8")
            self.assertIn("Not live yet.", page.read_text(encoding="utf-8"))
            archive = zipfile.ZipFile(io.BytesIO(outreach._site_zip(page)))
            self.assertEqual(archive.namelist(), ["index.html"])
            self.assertNotIn("Not live yet.", archive.read("index.html").decode())

    def test_calls_are_off_by_default(self):
        with patch.dict(os.environ, {"JARVIS_CALLS": "off"}):
            self.assertFalse(outreach.calling_configured())
            with self.assertRaises(outreach.OutreachError):
                outreach.place_call("+919822011111", "Casa", "", "script")

    def test_place_call_sends_the_agent_request(self):
        env = {"JARVIS_CALLS": "elevenlabs", "ELEVENLABS_API_KEY": "k", "ELEVENLABS_AGENT_ID": "agent",
               "ELEVENLABS_PHONE_NUMBER_ID": "num"}
        sent = {}

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            sent["url"], sent["body"], sent["key"] = request.full_url, json.loads(request.data), request.headers["Xi-api-key"]
            return Response(b'{"success": true}')

        with patch.dict(os.environ, env), patch.object(outreach.urllib.request, "urlopen", fake_urlopen):
            self.assertEqual(outreach.place_call("0832 227 1234", "Sea Breeze", "https://s", "Hi"),
                             "Calling Sea Breeze now.")
        self.assertEqual(sent["url"], outreach.ELEVENLABS_CALL_URL)
        self.assertEqual(sent["body"]["to_number"], "+918322271234")
        self.assertEqual(sent["body"]["conversation_initiation_client_data"]["dynamic_variables"]["site_url"], "https://s")
        self.assertEqual(sent["key"], "k")


class WiringTests(unittest.TestCase):
    def test_tools_registered_and_kept_in_foreground(self):
        for name in ("start_job", "job_status", "cancel_job", "show_job", "list_reviews", "approve_review", "reject_review"):
            self.assertIn(name, tools.TOOLS)
        self.assertIn("start_job", agent.FOREGROUND_TOOLS)
        self.assertIn("job_publish", tools.CONFIRMED_ACTIONS)
        self.assertIn("start_job", agent._planner_prompt())

    def test_job_errors_become_tool_errors(self):
        with patch.object(jobs, "start", side_effect=jobs.JobError("busy")):
            with self.assertRaises(tools.ToolError):
                tools.execute("start_job", {"goal": "x"})


if __name__ == "__main__":
    unittest.main()
