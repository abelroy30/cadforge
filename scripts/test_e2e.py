#!/usr/bin/env python3
"""cadforge L3 — the end-to-end suite over HTTP (docs/E2E_TEST_PLAN.md §5).

This harness starts the studio itself on a scratch data dir, drives every step
over HTTP with the fake trainer (tests/fixtures/fake_trainer.py) standing in for
the real one, and exits non-zero on the first failed assertion. No GPU, no model
weights, no FreeCAD: phases A–C are the studio-side protocol, and the fixture
speaks it. Phases D–G land with N2 of docs/HANDOFF.md; the harness is structured
so they slot in as more phase functions.

What it proves, in the plan's own ids:

  A  the environment: system probe, the honest trainer ladder, model
     auto-discovery and registry dedupe
  B  data in: uploads, dataset pairing, the manifest guards, and the run
     refusal for a dataset with nothing to learn from
  C  the training run: the happy path, the curve, the verdict, the tree-diff
     outputs, the manifest handoff, the crash, the cancel, the delete guards
     and the SSE stream

Every assertion here is one the plan already names (§5) or a trap the plan says
must stay pinned (§8). Do not weaken one to make a case pass — an L3 failure
names the broken arrow.

Run:  python scripts/test_e2e.py            (needs a built cadforge binary)
      python scripts/test_e2e.py --keep     (keep the scratch dir for inspection)
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FIXTURE = REPO / "tests" / "fixtures" / "fake_trainer.py"
STATIC = REPO / "static"
# The happy-path trainer emits this many CADFORGE_STEP lines; the curve check
# pins against it. Keep in step with tests/fixtures/fake_trainer.py.
FAKE_STEPS = 5
VAL_PCT = 10  # the studio's default held-out share; the server is told explicitly

TERMINAL = {"succeeded", "failed", "cancelled"}


class CaseError(Exception):
    pass


def check(cond, cid, msg):
    if not cond:
        raise CaseError(f"[{cid}] {msg}")


def ok(cid, what):
    print(f"  [{cid}] {what} ... ok")


# --------------------------------------------------------------------- http


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    """One cadforge process on a scratch data dir, started and stopped by us."""

    def __init__(self, name, data, env_extra, log_path):
        self.name = name
        self.data = Path(data)
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log_path = Path(log_path)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("CADFORGE_")}
        # The studio must not open a browser, and the held-out share is pinned so
        # the split maths in this harness means the same thing it does.
        self.env["CADFORGE_NO_OPEN"] = "1"
        self.env["CADFORGE_VAL_PCT"] = str(VAL_PCT)
        self.env["RUST_LOG"] = "warn"
        self.env.update(env_extra)
        self.proc = None
        self.seen_pids = set()
        self._log = None

    def start(self, timeout=30):
        cmd = [
            str(BINARY),
            "--port",
            str(self.port),
            "--data",
            str(self.data),
            "--static",
            str(STATIC),
        ]
        self._log = self.log_path.open("wb")
        self.proc = subprocess.Popen(
            cmd, cwd=str(CWD), env=self.env, stdout=self._log, stderr=subprocess.STDOUT
        )
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise CaseError(
                    f"[{self.name}] server exited early ({self.proc.returncode}); "
                    f"log tail:\n{self.log_tail()}"
                )
            try:
                status, _, _ = self.request("GET", "/api/state", timeout=3)
                if status == 200:
                    return self
            except Exception:
                pass
            time.sleep(0.2)
        self.stop()
        raise CaseError(
            f"[{self.name}] server never became ready; log tail:\n{self.log_tail()}"
        )

    def stop(self):
        """Cancel anything still running, then take the process down.

        A server stopped with a run mid-flight would orphan its trainer, so the
        drain comes first: every non-terminal run is cancelled and waited out.
        Any trainer process this harness ever saw that is still alive is killed
        too, so a failed case cannot leak a hanging python behind it.
        """
        if self.proc is None:
            return
        try:
            state = self.get_json("/api/state", timeout=5)
            for run in state.get("runs", []):
                if run["status"] not in TERMINAL:
                    try:
                        self.request("POST", f"/api/runs/{run['id']}/cancel", timeout=5)
                    except Exception:
                        pass
            deadline = time.time() + 10
            while time.time() < deadline:
                state = self.get_json("/api/state", timeout=5)
                if all(r["status"] in TERMINAL for r in state.get("runs", [])):
                    break
                time.sleep(0.25)
        except Exception:
            pass
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        for pid in list(self.seen_pids):
            kill_pid(pid)
        self.seen_pids.clear()
        if self._log is not None:
            self._log.close()
            self._log = None

    def log_tail(self, n=40):
        try:
            lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-n:])
        except Exception:
            return "(no log)"

    def request(self, method, path, body=None, headers=None, timeout=30):
        url = self.base + path
        data = None
        headers = dict(headers or {})
        if body is not None:
            if isinstance(body, (bytes, bytearray)):
                data = bytes(body)
                headers.setdefault("Content-Type", "application/octet-stream")
            else:
                data = json.dumps(body).encode("utf-8")
                headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def get_json(self, path, timeout=30):
        status, _, body = self.request("GET", path, timeout=timeout)
        if status != 200:
            raise CaseError(f"GET {path} -> {status}: {body[:300]!r}")
        return json.loads(body)

    def post_json(self, path, body=None, timeout=30):
        status, _, resp = self.request("POST", path, body=body, timeout=timeout)
        return status, json.loads(resp) if resp else None

    def get_run(self, run_id):
        state = self.get_json("/api/state")
        for run in state["runs"]:
            if run["id"] == run_id:
                return run
        return None

    def wait_run(self, run_id, timeout=60, what=""):
        """Poll until the run reaches a terminal status. Finite, always: a
        deadlock in the pipeline must show up as a timeout, not a hang (trap 7)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            run = self.get_run(run_id)
            if run is not None and run["status"] in TERMINAL:
                return run
            time.sleep(0.2)
        raise CaseError(
            f"timed out after {timeout}s waiting for run {run_id} {what}; "
            f"last state: {self.get_run(run_id)}"
        )


def pid_alive(pid):
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def kill_pid(pid):
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=10)
        else:
            os.kill(pid, 9)
    except Exception:
        pass


# ---------------------------------------------------------------------- sse


class SseCollector:
    """Reads /api/events in a thread, collecting (event, data) pairs."""

    def __init__(self, server):
        self.server = server
        self.events = []
        self.ready = threading.Event()
        self._stop = threading.Event()
        self._resp = None

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()
        # The subscription is established when the response headers arrive, so
        # waiting for `ready` makes the collector race-free against the run it
        # is about to watch.
        if not self.ready.wait(timeout=10):
            raise CaseError("[C9] the SSE stream never opened")

    def _run(self):
        try:
            req = urllib.request.Request(self.server.base + "/api/events")
            self._resp = urllib.request.urlopen(req, timeout=30)
            self.ready.set()
            event = "message"
            for raw in self._resp:
                if self._stop.is_set():
                    break
                line = raw.decode("utf-8", "replace").strip("\r\n")
                if line.startswith("event:"):
                    event = line[len("event:") :].strip()
                elif line.startswith("data:"):
                    try:
                        data = json.loads(line[len("data:") :])
                    except Exception:
                        continue
                    self.events.append((event, data))
        except Exception:
            pass

    def stop(self):
        self._stop.set()
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass

    def for_run(self, run_id):
        return [d for ev, d in self.events if ev == "run" and d.get("id") == run_id]


# ------------------------------------------------------------ the fixtures


def split_of(asset_id, val_pct=VAL_PCT):
    """The studio's split rule, reimplemented: FNV-1a over the picture's id.
    Pinning it here means a change in src/dataset.rs that moves a part between
    train and eval fails here, instead of quietly leaking a memorised part into
    the held-out side."""
    h = 0x811C9DC5
    for b in asset_id.encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return "val" if h % 100 < val_pct else "train"


def upload(server, name, path):
    q = urllib.parse.quote(name)
    status, _, body = server.request(
        "POST", f"/api/assets?name={q}", body=Path(path).read_bytes()
    )
    if status != 200:
        raise CaseError(f"upload {name} -> {status}: {body[:300]!r}")
    return json.loads(body)


# ------------------------------------------------------------------ phases


def phase_a_env(g1):
    """A1, A2, A4a — against the server with no trainer configured."""
    # A1: the system probe answers, and says what it found honestly.
    info = g1.get_json("/api/system", timeout=60)
    check(isinstance(info.get("os"), str) and info["os"], "A1", "no os reported")
    check(isinstance(info["python"]["cuda"], bool), "A1", "cuda is not a bool")
    check(
        info["gpu"]["present"] == (info["gpu"]["name"] != ""),
        "A1",
        "gpu.present and gpu.name disagree",
    )
    if info["python"]["cuda"]:
        check(info["gpu"]["present"], "A1", "cuda is true but no NVIDIA card is named")
    check(info.get("advice"), "A1", "no advice given")
    ok("A1", "system")

    # A2: with no CADFORGE_TRAINER, the ladder is the simulation's — every rung
    # it has, honestly (trap 5: the honest ladder).
    t = g1.get_json("/api/trainer")
    check(t["name"] == "cadforge-sim", "A2", f"name is {t['name']!r}")
    check(t.get("external") is None, "A2", "external trainer claimed with none set")
    check(len(t["stages"]) == 8, "A2", f"{len(t['stages'])} stages, expected 8")
    check(
        any(s["label"] == "Save checkpoint" for s in t["stages"]),
        "A2",
        "the Save checkpoint rung is missing",
    )
    ok("A2", "trainer ladder (sim)")

    # A4a: weights that exist on disk register themselves at startup.
    state = g1.get_json("/api/state")
    found = [m for m in state["models"] if m["name"] == "fake-vl"]
    check(len(found) == 1, "A4a", f"fake-vl rows: {len(found)}")
    check(
        "discovered from" in found[0].get("notes", ""),
        "A4a",
        "the row does not say where it came from",
    )
    check(
        found[0].get("architecture") == "qwen3_vl",
        "A4a",
        "architecture not read from config",
    )
    ok("A4a", "model auto-discovery")


def phase_a_external(g2):
    """A3, A4b — against the server with the trainer configured."""
    # A3: with CADFORGE_TRAINER set, the ladder is the external command — one
    # stage, not eight stages of theatre (trap 5).
    t = g2.get_json("/api/trainer")
    check(t["name"].startswith("external:"), "A3", f"name is {t['name']!r}")
    check(len(t["stages"]) == 1, "A3", f"{len(t['stages'])} stages, expected 1")
    check(
        t["stages"][0]["label"] == "External trainer",
        "A3",
        f"stage is {t['stages'][0]['label']!r}",
    )
    ok("A3", "trainer ladder (external)")

    # A4b: a second startup registers nothing — the name is already there.
    state = g2.get_json("/api/state")
    found = [m for m in state["models"] if m["name"] == "fake-vl"]
    check(len(found) == 1, "A4b", f"fake-vl rows after restart: {len(found)}")
    ok("A4b", "second startup registers nothing")


def phase_a_dedupe(g6):
    """A4c — the registry dedupe keeps the deployed row (trap 6)."""
    state = g6.get_json("/api/state")
    dupes = [m for m in state["models"] if m["name"] == "dup-model"]
    check(len(dupes) == 1, "A4c", f"dup-model rows after dedupe: {len(dupes)}")
    check(
        dupes and dupes[0]["id"] == "new-row",
        "A4c",
        "the deployed row did not survive (kept "
        + (dupes[0]["id"] if dupes else "nothing")
        + ")",
    )
    ok("A4c", "dedupe keeps the deployed row")


def phase_b(g2, box_step, box_png):
    print("Phase B — data in")

    # B1: uploads land, are listed, and serve their bytes back. (The /preview
    # route is for SolidWorks' embedded previews; for an uploaded STEP or image
    # the serving contract is /file, and a STEP's reading is /history.)
    step_asset = upload(g2, "box.step", box_step)
    check(step_asset["kind"] == "step", "B1", f"kind is {step_asset['kind']!r}")
    check(step_asset["lane"] == "step", "B1", f"lane is {step_asset['lane']!r}")
    state = g2.get_json("/api/state")
    check(
        any(a["id"] == step_asset["id"] for a in state["assets"]),
        "B1",
        "the asset is not in /api/state",
    )
    _, _, back = g2.request("GET", f"/api/assets/{step_asset['id']}/file")
    check(back == Path(box_step).read_bytes(), "B1", "the file did not come back whole")
    hist = g2.get_json(f"/api/assets/{step_asset['id']}/history")
    check("summary" in hist, "B1", "no reconstructed history for a STEP part")

    img_asset = upload(g2, "box-iso.png", box_png)
    check(img_asset["kind"] == "image", "B1", f"kind is {img_asset['kind']!r}")
    _, _, png_back = g2.request("GET", f"/api/assets/{img_asset['id']}/file")
    check(png_back[:4] == b"\x89PNG", "B1", "the picture did not come back as a PNG")
    ok("B1", "uploads listed and served")

    # B2: a dataset pairs the picture with the document by name, and the
    # manifest says so honestly — pairs, program, counts, split.
    status, ds = g2.post_json(
        "/api/datasets", {"name": "e2e-box", "asset_ids": [step_asset["id"], img_asset["id"]]}
    )
    check(status == 200, "B2", f"dataset create -> {status}")
    m = g2.get_json(f"/api/datasets/{ds['id']}/export")
    check(m["counts"]["pictures"] == 1, "B2", f"pictures: {m['counts']}")
    check(m["counts"]["with_program"] == 1, "B2", f"with_program: {m['counts']}")
    pair = m["pairs"][0]
    check(pair["image_name"] == "box-iso.png", "B2", f"pair image is {pair['image_name']!r}")
    check(pair["source"] == "box.step", "B2", f"pair source is {pair['source']!r}")
    check(pair["program"] and pair["program"].get("ops"), "B2", "the pair carries no program")
    check(pair["target"] == "reconstructed_from_geometry", "B2", f"target is {pair['target']!r}")
    expect = split_of(img_asset["id"])
    check(
        pair["split"] == expect,
        "B2",
        f"split is {pair['split']!r}, the studio's hash says {expect!r}",
    )
    check(
        m["counts"]["documents_without_a_picture"] == 0,
        "B2",
        "the paired document was reported unpaired",
    )
    ok("B2", "dataset pairs picture with document")

    # B3: a picture with no document is reported unpaired, with nothing to learn.
    lonely = upload(g2, "lonely.png", box_png)
    status, lds = g2.post_json(
        "/api/datasets", {"name": "e2e-lonely", "asset_ids": [lonely["id"]]}
    )
    check(status == 200, "B3", f"dataset create -> {status}")
    m = g2.get_json(f"/api/datasets/{lds['id']}/export")
    check(m["counts"]["with_program"] == 0, "B3", f"with_program: {m['counts']}")
    # `source` is skipped when absent, so an unpaired picture has no key at all.
    check("source" not in m["pairs"][0], "B3", "the lonely picture found a document")
    check(
        m["counts"]["pictures_without_a_document"] == 1,
        "B3",
        "unpaired picture not reported",
    )
    ok("B3", "program-less picture reported")

    # B4: a run on a program-less dataset never starts — the refusal names why.
    status, body = g2.post_json(
        "/api/runs", {"base_model_id": MODEL_ID, "dataset_id": lds["id"]}
    )
    check(status == 400, "B4", f"run create -> {status}, expected 400")
    check(
        "carries an operation program" in (body or {}).get("error", ""),
        "B4",
        f"error is {(body or {}).get('error')!r}",
    )
    ok("B4", "program-less dataset refused")

    # The dataset the C-phase runs use: enough views that at least one pair
    # lands on the training side of the split (the split is a hash, so a single
    # picture could legitimately fall on the held-out side).
    ids = [step_asset["id"], img_asset["id"]]
    for name in ["box-front.png", "box-top.png", "box-back.png"]:
        ids.append(upload(g2, name, REPO / "samples" / name)["id"])
    run_ds = None
    for _ in range(4):
        status, ds = g2.post_json(
            "/api/datasets", {"name": "e2e-box-train", "asset_ids": list(ids)}
        )
        check(status == 200, "B4", f"train dataset create -> {status}")
        m = g2.get_json(f"/api/datasets/{ds['id']}/export")
        if m["counts"]["train"] >= 1:
            run_ds = ds["id"]
            break
        # Every pair landed on the held-out side: add more views and try again.
        for name in ["box-left.png", "box-right.png", "box-bottom.png", "box-sheet.png"]:
            ids.append(upload(g2, name, REPO / "samples" / name)["id"])
    check(run_ds is not None, "B4", "no dataset could be made trainable in 4 tries")
    ok("B4", "trainable dataset assembled")
    return run_ds


def phase_c_main(g2, run_ds):
    """C1, C2, C4, C5, C9 and the deployment guards — the happy path."""
    print("Phase C — the training run (fake trainer)")

    # C9 + C1: the happy path, watched live on the SSE stream.
    collector = SseCollector(g2)
    collector.start()
    status, run = g2.post_json(
        "/api/runs", {"name": "e2e-c1", "base_model_id": MODEL_ID, "dataset_id": run_ds}
    )
    check(status == 200, "C1", f"run create -> {status}")
    run_id = run["id"]
    final = g2.wait_run(run_id, timeout=90, what="(happy path)")

    # C1: terminal success is `succeeded` (serde lowercase — trap 1), the stage
    # ends as the trainer's verdict, and the run says when it finished.
    check(final["status"] == "succeeded", "C1", f"status is {final['status']!r}")
    check(final["stage"] == "Converged", "C1", f"stage is {final['stage']!r}")
    check(abs(final["progress"] - 1.0) < 1e-6, "C1", f"progress is {final['progress']}")
    check(final.get("finished_at"), "C1", "finished_at not set")
    check(final["note"].startswith("converged:"), "C1", f"note is {final['note']!r}")
    ok("C1", "happy path succeeded, converged verdict kept")

    # C2: the curve is the protocol, line for line.
    curve = final["curve"]
    check(
        len(curve) == FAKE_STEPS,
        "C2",
        f"curve has {len(curve)} points, expected {FAKE_STEPS}",
    )
    check([p["step"] for p in curve] == list(range(1, FAKE_STEPS + 1)), "C2", "steps are not 1..N")
    means = [p["mean"] for p in curve]
    check(all(b >= a for a, b in zip(means, means[1:])), "C2", f"mean is not non-decreasing: {means}")
    for p in curve:
        check(
            all(k in p for k in ("step", "reward", "mean", "best", "stage")),
            "C2",
            f"a curve point is missing fields: {p}",
        )
    ok("C2", "curve carried through, mean non-decreasing")

    # C4: the trainer's files are reported as outputs, by tree-diff.
    outputs = final["outputs"]
    check(any("adapter/" in o for o in outputs), "C4", f"no adapter in outputs: {outputs}")
    check(
        any(o.endswith("training-report.json") for o in outputs),
        "C4",
        f"no report in outputs: {outputs}",
    )
    log_msgs = [l["message"] for l in final["log"]]
    check(
        any(m.startswith("trainer wrote ") for m in log_msgs),
        "C4",
        "the log does not say what the trainer wrote",
    )
    ok("C4", "tree-diff outputs reported")

    # C5: the manifest handoff — the dataset file exists, and the trainer saw
    # the output directory and the run it belonged to.
    run_dir = g2.data / "runs" / run_id
    dataset_file = run_dir / "dataset.json"
    check(dataset_file.is_file(), "C5", "runs/<id>/dataset.json was not written")
    manifest = json.loads(dataset_file.read_text(encoding="utf-8"))
    check(manifest.get("pairs") and manifest.get("counts"), "C5", "dataset.json is not a manifest")
    report = json.loads((run_dir / "training-report.json").read_text(encoding="utf-8"))
    check(
        os.path.normcase(os.path.normpath(report["out_dir"]))
        == os.path.normcase(os.path.normpath(str(run_dir))),
        "C5",
        f"the trainer saw out_dir {report['out_dir']!r}, expected {run_dir}",
    )
    check(
        os.path.normcase(os.path.normpath(report["dataset"]))
        == os.path.normcase(os.path.normpath(str(dataset_file))),
        "C5",
        "the trainer did not see the dataset file it was handed",
    )
    check(report.get("run_id") == run_id, "C5", "the run payload did not carry its own id")
    ok("C5", "manifest and output dir handed over")

    # C9: the SSE stream showed the run's state changes, in order.
    time.sleep(1.0)  # let the last events land
    collector.stop()
    seen = [d["status"] for d in collector.for_run(run_id)]
    for want in ("queued", "running", "succeeded"):
        check(want in seen, "C9", f"the SSE stream never showed {want!r} (saw {seen})")
    i_q, i_r, i_s = seen.index("queued"), seen.index("running"), seen.index("succeeded")
    check(i_q < i_r < i_s, "C9", f"states arrived out of order: {seen}")
    ok("C9", "SSE queued → running → succeeded")

    # C8 (guards that need a deployment): deploy the finished run, then the
    # guards refuse to delete it or an unknown id.
    status, dep = g2.post_json(f"/api/runs/{run_id}/deploy")
    check(status == 200, "C8", f"deploy -> {status}")
    adapter = Path(dep["adapter"])
    check(adapter.is_dir(), "C8", f"the deployed adapter path does not exist: {adapter}")
    # The deployment carries the model's *name*, not its UUID — passing the UUID
    # made from_pretrained fail (trap 2).
    check(
        dep["base_model"] == "fake-base" and dep["base_model"] != MODEL_ID,
        "C8",
        f"base_model is {dep['base_model']!r}, expected the name 'fake-base'",
    )
    check(dep.get("base_model_id") == MODEL_ID, "C8", "base_model_id missing")
    status, _, body = g2.request("DELETE", f"/api/runs/{run_id}")
    check(status == 400, "C8", f"delete a deployed run -> {status}, expected 400")
    check("undeploy" in json.loads(body).get("error", ""), "C8", "the refusal does not say undeploy")
    status, _, _ = g2.request("DELETE", "/api/runs/does-not-exist")
    check(status == 404, "C8", f"delete unknown -> {status}, expected 404")
    ok("C8", "deploy guards: deployed run and unknown id")

    # Undeploy: the studio goes back to answering by default.
    status, _, _ = g2.request("DELETE", "/api/deployment")
    check(status == 204, "C8", f"undeploy -> {status}, expected 204")
    ok("C8", "undeploy")


def phase_c3(g3, run_ds):
    """C3 — a non-converged verdict keeps its own stage and note (trap 4)."""
    status, run = g3.post_json(
        "/api/runs", {"name": "e2e-c3", "base_model_id": MODEL_ID, "dataset_id": run_ds}
    )
    check(status == 200, "C3", f"run create -> {status}")
    final = g3.wait_run(run["id"], timeout=90, what="(non-converged)")
    check(final["status"] == "succeeded", "C3", f"status is {final['status']!r}")
    check(
        final["note"].startswith("stopped without converging:"),
        "C3",
        f"note is {final['note']!r}",
    )
    check(
        final["stage"] == "Stopped - not converged",
        "C3",
        f"stage is {final['stage']!r} — a non-converged run was relabelled",
    )
    ok("C3", "non-converged verdict kept distinct")


def phase_c6(g4, run_ds):
    """C6 — a crashing trainer fails the run, and its stderr lands in the log."""
    status, run = g4.post_json(
        "/api/runs", {"name": "e2e-c6", "base_model_id": MODEL_ID, "dataset_id": run_ds}
    )
    check(status == 200, "C6", f"run create -> {status}")
    final = g4.wait_run(run["id"], timeout=90, what="(crash)")
    check(final["status"] == "failed", "C6", f"status is {final['status']!r}")
    check(final["stage"] == "Failed", "C6", f"stage is {final['stage']!r}")
    check(final.get("finished_at"), "C6", "finished_at not set")
    log_msgs = [l["message"] for l in final["log"]]
    check(
        any("simulated crash" in m for m in log_msgs),
        "C6",
        "the trainer's stderr was not captured into the log",
    )
    ok("C6", "crash failed the run, stderr captured")


def phase_c7(g5, run_ds):
    """C7 and the running-delete guard — a hanging trainer is cancelled for real."""
    status, run = g5.post_json(
        "/api/runs", {"name": "e2e-c7", "base_model_id": MODEL_ID, "dataset_id": run_ds}
    )
    check(status == 200, "C7", f"run create -> {status}")
    hang_id = run["id"]
    pid_file = g5.data / "runs" / hang_id / "trainer.pid"
    pid = None
    deadline = time.time() + 30
    while time.time() < deadline:
        r = g5.get_run(hang_id)
        if r and r["status"] == "running" and pid_file.is_file():
            pid = int(pid_file.read_text().strip())
            break
        time.sleep(0.2)
    check(pid is not None, "C7", "the hanging trainer never started")
    g5.seen_pids.add(pid)

    # C8 (running): deleting a run that is still going is refused.
    status, _, body = g5.request("DELETE", f"/api/runs/{hang_id}")
    check(status == 400, "C8", f"delete a running run -> {status}, expected 400")
    check("cancel" in json.loads(body).get("error", ""), "C8", "the refusal does not say cancel")

    status, _, _ = g5.request("POST", f"/api/runs/{hang_id}/cancel")
    check(status == 200, "C7", f"cancel -> {status}")
    # The pipeline notices, kills the trainer's process tree, and logs it.
    said = False
    deadline = time.time() + 30
    while time.time() < deadline:
        r = g5.get_run(hang_id)
        if r and any("run cancelled" in l["message"] for l in r["log"]):
            said = True
            break
        time.sleep(0.2)
    check(said, "C7", "the run never logged 'run cancelled'")
    # The process is really gone — not just relabelled.
    deadline = time.time() + 15
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.25)
    check(not pid_alive(pid), "C7", f"trainer pid {pid} is still alive after cancel")
    time.sleep(2.0)
    r = g5.get_run(hang_id)
    check(
        r["status"] == "cancelled",
        "C7",
        f"status became {r['status']!r} after the kill — a cancelled run was resurrected",
    )
    ok("C7", "cancel kills the trainer, run stays cancelled")

    # C8 (finished): a terminal run deletes, and its folder goes with it.
    status, _, _ = g5.request("DELETE", f"/api/runs/{hang_id}")
    check(status == 204, "C8", f"delete a finished run -> {status}, expected 204")
    check(
        not (g5.data / "runs" / hang_id).exists(),
        "C8",
        "the run's folder survived its deletion",
    )
    ok("C8", "finished run deletes with its folder")


def main():
    global BINARY, CWD, MODEL_ID
    keep = "--keep" in sys.argv

    # The Windows console here is cp1252, and the case names carry arrows and
    # section marks: UTF-8 with replacement, so a case can never die on print.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    # The binary to drive: release if it is there, else debug, else say so.
    exe = "cadforge.exe" if os.name == "nt" else "cadforge"
    for candidate in (
        REPO / "target" / "release" / exe,
        REPO / "target" / "debug" / exe,
    ):
        if candidate.is_file():
            BINARY = candidate
            break
    else:
        sys.exit("no cadforge binary found — run `cargo build` first")

    # The trainer command goes through cmd.exe / sh -c; a path with a space in
    # it would need quoting this harness does not do, so say so up front.
    for p in (sys.executable, str(FIXTURE), str(BINARY)):
        if " " in p:
            sys.exit(f"this harness needs space-free paths (got {p!r})")

    scratch = Path(tempfile.mkdtemp(prefix="cadforge-e2e-"))
    CWD = scratch / "cwd"
    data = scratch / "data"
    CWD.mkdir()
    data.mkdir()
    # A weights folder that registers itself at startup (A4).
    models = CWD / "models" / "fake-vl"
    models.mkdir(parents=True)
    (models / "config.json").write_text(
        json.dumps(
            {
                "model_type": "qwen3_vl",
                "architectures": ["Qwen3VLForConditionalGeneration"],
                "max_position_embeddings": 131048,
            }
        ),
        encoding="utf-8",
    )
    (models / "model.safetensors").write_bytes(b"")

    trainer_cmd = f"{sys.executable} {FIXTURE}"
    print("cadforge L3 — phases A–C (docs/E2E_TEST_PLAN.md §5)")
    print(f"  binary:  {BINARY}")
    print(f"  python:  {sys.executable}")
    print(f"  scratch: {scratch}")

    servers = []
    started = time.time()
    try:
        # G1: no trainer configured — the simulation's ladder. It shares the data
        # dir with G2 on purpose: A4b checks that a second startup registers
        # nothing, which only means something if fake-vl is already there.
        g1 = Server("G1", data, {}, scratch / "g1.log").start()
        servers.append(g1)

        phase_a_env(g1)
        g1.stop()
        servers.remove(g1)

        # G2: the fake trainer, happy path. One server at a time throughout the
        # run: several instances on one data dir would each hold their own copy
        # of db.json and the last save to land would win — the deployment would
        # vanish under a later server's feet.
        g2 = Server("G2", data, {"CADFORGE_TRAINER": trainer_cmd}, scratch / "g2.log").start()
        servers.append(g2)

        # The model every run is trained against: a registry row, not a folder.
        status, model = g2.post_json("/api/models", {"name": "fake-base", "kind": "base"})
        check(status == 200, "A", f"model create -> {status}")
        MODEL_ID = model["id"]

        phase_a_external(g2)

        # G6: a pre-seeded registry with a duplicate row and a deployment pointing
        # at the newer one — dedupe must keep the deployed row (A4c, trap 6).
        dedupe_data = scratch / "data-dedupe"
        dedupe_data.mkdir()
        (dedupe_data / "db.json").write_text(
            json.dumps(
                {
                    "models": [
                        {
                            "id": "old-row",
                            "name": "dup-model",
                            "kind": "base",
                            "created_at": "2026-01-01T00:00:00Z",
                        },
                        {
                            "id": "new-row",
                            "name": "dup-model",
                            "kind": "base",
                            "created_at": "2026-06-01T00:00:00Z",
                        },
                    ],
                    "deployment": {
                        "run_id": "gone-run",
                        "adapter": "x",
                        "base_model": "dup-model",
                        "base_model_id": "new-row",
                        "deployed_at": "2026-06-02T00:00:00Z",
                    },
                }
            ),
            encoding="utf-8",
        )
        g6 = Server("G6", dedupe_data, {}, scratch / "g6.log").start()
        servers.append(g6)
        phase_a_dedupe(g6)
        g6.stop()
        servers.remove(g6)

        run_ds = phase_b(
            g2, REPO / "tests" / "fixtures" / "box.step", REPO / "tests" / "fixtures" / "box-iso.png"
        )
        phase_c_main(g2, run_ds)
        g2.stop()
        servers.remove(g2)

        # Each scenario below restarts the same data dir with one flag set: the
        # verdict, the crash, the hang. The db carries the runs and the dataset
        # forward, exactly as it would for a user clicking through the studio.
        g3 = Server(
            "G3",
            data,
            {"CADFORGE_TRAINER": trainer_cmd, "FAKE_DONE_CONVERGED": "false"},
            scratch / "g3.log",
        ).start()
        servers.append(g3)
        phase_c3(g3, run_ds)
        g3.stop()
        servers.remove(g3)

        g4 = Server(
            "G4", data, {"CADFORGE_TRAINER": trainer_cmd, "FAKE_EXIT": "1"}, scratch / "g4.log"
        ).start()
        servers.append(g4)
        phase_c6(g4, run_ds)
        g4.stop()
        servers.remove(g4)

        g5 = Server(
            "G5", data, {"CADFORGE_TRAINER": trainer_cmd, "FAKE_HANG": "1"}, scratch / "g5.log"
        ).start()
        servers.append(g5)
        phase_c7(g5, run_ds)
        g5.stop()
        servers.remove(g5)
    except (CaseError, Exception) as e:
        kind = "FAIL" if isinstance(e, CaseError) else "ERROR"
        print(f"\n{kind}: {e}", file=sys.stderr)
        for s in servers:
            try:
                s.stop()
            except Exception:
                pass
        if keep:
            print(f"  scratch kept at {scratch}", file=sys.stderr)
        else:
            shutil.rmtree(scratch, ignore_errors=True)
        sys.exit(1 if kind == "FAIL" else 2)

    if keep:
        print(f"  scratch kept at {scratch}")
    print(f"A–C: all cases ok in {time.time() - started:.1f}s")


if __name__ == "__main__":
    main()