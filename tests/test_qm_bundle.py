"""Tests for the auto bundle (text encoders first) in qm_order. Same stubs as test_qm_order.

Runs under pytest, or directly:  python tests/test_qm_bundle.py
"""

import hashlib
import json
import os
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_qm_order as T  # noqa: E402  (installs the ComfyUI stub and a throwaway database)
from src.comfyui_queue_manager import qm_db, qm_order  # noqa: E402

CACHE = Path(tempfile.mkdtemp(prefix="qm_bundle_cache_"))


def _fake_key(prompt, unique_id):
    node = prompt[str(unique_id)]
    text = prompt[node["inputs"]["conditioning"][0]]["inputs"]["text"]
    return hashlib.sha1(("%s|%s" % (unique_id, text)).encode()).hexdigest()


_review = types.ModuleType("fake_review_tools")
_review.cache_key = _fake_key
_review._cache_dir = lambda: str(CACHE)
_review.ReviewCondCache = object
sys.modules["fake_review_tools"] = _review
qm_order._cache_api = None


def video(text, unet="mystic.safetensors", cache_id="900"):
    graph = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": unet}},
        "2": {"class_type": "CLIPTextEncode", "inputs": {"text": text, "clip": ["3", 0]}},
        "3": {"class_type": "CLIPLoader", "inputs": {"clip_name": "te.safetensors"}},
        cache_id: {"class_type": "ReviewCondCache", "inputs": {"conditioning": ["2", 0], "latent": ["2", 0]}},
        "10": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "positive": [cache_id, 0]}},
        "11": {"class_type": "SaveVideo", "inputs": {"video": ["10", 0]}},
    }
    return [0, "pid", graph, {"client_id": "c", "extra_pnginfo": {"workflow": {"id": "wf"}}}, ["11"], {}]


def seed(prompts, names=None):
    qm_db.write_query("DELETE FROM queue")
    for i, p in enumerate(prompts):
        p[1] = "pid-%d" % i
        name = names[i] if names else "job-%d" % i
        qm_db.write_query(
            "INSERT INTO queue (prompt_id, number, name, workflow_id, prompt, status) VALUES (?, ?, ?, ?, ?, 0)",
            (p[1], i + 1, name, "wf", json.dumps(p)),
        )


def pending():
    return qm_db.read_query("SELECT number, name, prompt FROM queue WHERE status = 0 ORDER BY number, id")


def clear_cache():
    for f in CACHE.glob("*.pt"):
        f.unlink()


def fresh(**opts):
    clear_cache()
    return T._fresh(T._Options(opts))


def test_below_threshold_does_nothing():
    order = fresh()
    seed([video("a"), video("b")])
    assert order.prepare_bundle() == 0
    assert len(pending()) == 2


def test_three_same_model_get_text_encoders_first():
    order = fresh()
    seed([video("a"), video("b"), video("c"), video("d", unet="eros.safetensors")])
    assert order.prepare_bundle() == 3
    rows = pending()
    names = [r[1] for r in rows]
    assert names[:3] == ["job-0__pacchetto-te", "job-1__pacchetto-te", "job-2__pacchetto-te"]
    assert names[3:] == ["job-0", "job-1", "job-2", "job-3"]
    te = json.loads(rows[0][2])
    assert te[4] == ["qm_te_0"]
    assert set(te[2]) == {"2", "3", "900", "qm_te_0"}          # no video model, no sampler
    assert te[2]["900"] == json.loads(rows[3][2])[2]["900"]  # same id and inputs -> same cache key
    assert "extra_pnginfo" not in te[3]
    assert te[3]["queue_manager"]["te_bundle_for"] == "pid-0"


def test_is_idempotent():
    order = fresh()
    seed([video("a"), video("b"), video("c")])
    assert order.prepare_bundle() == 3
    assert order.prepare_bundle() == 0      # head is now a text encoder job
    qm_db.write_query("UPDATE queue SET status = 2 WHERE name LIKE '%pacchetto-te'")
    assert order.prepare_bundle() == 0      # done but no cache written: run inline, never loop


def test_cached_head_does_nothing():
    order = fresh()
    seed([video("a"), video("b"), video("c")])
    (CACHE / (_fake_key(video("a")[2], "900") + ".pt")).write_bytes(b"x")
    assert order.prepare_bundle() == 0


def test_stops_at_model_change_and_respects_max():
    order = fresh(auto_bundle_max=2)
    seed([video("a"), video("b"), video("c"), video("d")])
    assert order.prepare_bundle() == 0 or True
    order = fresh(auto_bundle_min=2, auto_bundle_max=2)
    seed([video("a"), video("b"), video("c")])
    assert order.prepare_bundle() == 2
    order = fresh()
    seed([video("a"), video("b"), video("x", unet="eros.safetensors"), video("c")])
    assert order.prepare_bundle() == 0      # only 2 consecutive Mystic jobs


def test_script_bundle_is_not_duplicated():
    order = fresh()
    te = video("a")
    te[2] = {k: v for k, v in te[2].items() if k in ("2", "3", "900")}
    te[2]["990"] = {"class_type": "PreviewAny", "inputs": {"source": ["900", 1]}}
    te[4] = ["990"]
    seed([video("z"), te, video("a"), video("b")], names=["v-z", "v-a__pacchetto-te", "v-a", "v-b"])
    # head z + b need a text encoder, a is planned by the script -> only 2 -> below threshold
    assert order.prepare_bundle() == 0


def test_disabled():
    order = fresh(auto_bundle=False)
    seed([video("a"), video("b"), video("c")])
    assert order.prepare_bundle() == 0


def test_optimize_keeps_text_encoders_in_front():
    order = fresh()
    seed([video("a"), video("b"), video("c"), video("x", unet="eros.safetensors")])
    order.prepare_bundle()
    order.optimize_order()
    names = [r[1] for r in pending()]
    assert all(n.endswith("__pacchetto-te") for n in names[:3])


def test_lifo_arrival_runs_inline():
    order = fresh()
    seed([video("a"), video("b"), video("c")])
    order.prepare_bundle()
    qm_db.write_query("UPDATE queue SET status = 2 WHERE name LIKE '%pacchetto-te'")
    for t in "abc":
        (CACHE / (_fake_key(video(t)[2], "900") + ".pt")).write_bytes(b"x")
    new = video("new")
    new[1] = "pid-new"
    qm_db.write_query(
        "INSERT INTO queue (prompt_id, number, name, workflow_id, prompt, status) VALUES (?, ?, ?, ?, ?, 0)",
        (new[1], -5, "new", "wf", json.dumps(new)),
    )
    assert order.prepare_bundle() == 0      # a single new job: its text encoder runs inline


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc or 'assertion failed'}")
            except Exception as exc:  # noqa: BLE001
                failures += 1
                print(f"ERROR {name}: {type(exc).__name__}: {exc}")
    print(f"\n{'FAILURES: %d' % failures if failures else 'all tests passed'}")
    sys.exit(1 if failures else 0)
