"""
Queue ordering features for ComfyUI Queue Manager.

On top of upstream Queue Manager this adds:
  * FIFO / LIFO submit mode (a newly queued job goes to the back or to the front),
  * manual reordering of pending jobs (up / down / top / bottom),
  * automatic grouping of pending jobs by the models / LoRAs they load, so that
    consecutive jobs reuse what is already in VRAM,
  * "auto bundle" (scene-gp, 28/11/2026): when the next job's text encoder output is not
    cached yet and at least `auto_bundle_min` consecutive pending jobs load the same video
    model, text-encoder-only jobs for up to `auto_bundle_max` of them are inserted in front,
    so the video model then loads once and stays in RAM for the whole run. It relies on the
    ReviewCondCache node (custom_nodes/review_tools): order only affects speed, never results.

Ordering is expressed purely through the `queue.number` column of the existing
schema (lower number = executed earlier), so no migration is needed.
"""

import copy
import json
import os
import sys
import uuid

from server import PromptServer

from .qm_db import get_conn, read_query, write_many
from .qm_log import qm_log

# Input names that carry the name of a heavyweight model file (several GB; the
# loads that are worth optimising for).
HEAVY_KEYS = {
    "ckpt_name",
    "checkpoint",
    "checkpoint_name",
    "unet_name",
    "model_name",
    "model_path",
    "diffusion_model",
    "diffusion_model_name",
    "gguf_name",
}

# Input names of lighter companion models. Still worth keeping together.
SUPPORT_KEYS = {
    "vae_name",
    "clip_name",
    "clip_name1",
    "clip_name2",
    "clip_name3",
    "clip_vision",
    "clip_vision_name",
    "text_encoder",
    "text_encoder_name",
    "control_net_name",
    "controlnet_name",
    "style_model_name",
    "upscale_model_name",
    "ipadapter_file",
}

# Values that mean "nothing selected".
EMPTY_VALUES = {"", "none", "null", "undefined", "no lora", "no_lora"}

MAX_WALK_DEPTH = 4

# ---- auto bundle (text encoder first) -------------------------------------------------------
COND_CACHE_CLASS = "ReviewCondCache"  # custom_nodes/review_tools: disk cache of conditioning + latent
TE_TAG = "__pacchetto-te"  # name suffix of text-encoder-only jobs (same as the scene-gp scripts)
TE_WORKFLOW_ID = "qm:te-bundle"  # kept apart from the videos' duration estimates
BUNDLE_DEFAULTS = {"auto_bundle": True, "auto_bundle_min": 3, "auto_bundle_max": 8}
BUNDLE_SCAN = 200  # pending rows looked at when planning a bundle

_cache_api = None


def cond_cache_api():
    """(cache_key, cache_dir) of review_tools, or None when the pack is not loaded."""
    global _cache_api
    if _cache_api is None:
        for module in list(sys.modules.values()):
            key = getattr(module, "cache_key", None)
            folder = getattr(module, "_cache_dir", None)
            if callable(key) and callable(folder) and hasattr(module, COND_CACHE_CLASS):
                _cache_api = (key, folder)
                break
    return _cache_api


def _item_graph(prompt_json):
    try:
        item = json.loads(prompt_json) if isinstance(prompt_json, str) else prompt_json
        graph = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
        return item, graph
    except Exception:
        return None, {}


def cache_nodes(graph):
    return sorted(k for k, n in graph.items() if isinstance(n, dict) and n.get("class_type") == COND_CACHE_CLASS)


def is_te_only(item, graph, name=""):
    """A text-encoder-only job: tagged by name, or every output is a PreviewAny fed by the cache node."""
    if TE_TAG in (name or ""):
        return True
    if not cache_nodes(graph):
        return False
    outputs = item[4] if item is not None and len(item) > 4 and isinstance(item[4], list) else []
    return bool(outputs) and all((graph.get(str(o)) or {}).get("class_type") == "PreviewAny" for o in outputs)


def te_only_graph(graph):
    """Subgraph upstream of every ReviewCondCache node (ids unchanged: the cache key depends on them)
    plus one PreviewAny per cache node, so only the text encoder runs and the cache gets written."""
    roots = cache_nodes(graph)
    keep, todo = set(), list(roots)
    while todo:
        n = todo.pop()
        if n in keep or n not in graph:
            continue
        keep.add(n)
        for v in (graph[n].get("inputs") or {}).values():
            if isinstance(v, list) and len(v) == 2 and str(v[0]) in graph:
                todo.append(str(v[0]))
    out = {k: copy.deepcopy(graph[k]) for k in keep}
    outputs = []
    for i, root in enumerate(roots):
        nid = "qm_te_%d" % i
        out[nid] = {
            "class_type": "PreviewAny",
            "_meta": {"title": "pacchetto: solo text encoder"},
            "inputs": {"source": [root, 1]},
        }
        outputs.append(nid)
    return out, outputs


def _walk(key, value, out, depth=0):
    """Collect (input name, string value) pairs out of a node's inputs.

    Node links are encoded as ["<node_id>", <output_index>] and carry no file
    name, so they are skipped. Some custom nodes (power LoRA loaders and the
    like) nest their selections in dicts or lists, hence the recursion.
    """
    if isinstance(value, str):
        out.append((key, value))
        return

    if depth >= MAX_WALK_DEPTH:
        return

    if isinstance(value, dict):
        for k, v in value.items():
            _walk(k if isinstance(k, str) else key, v, out, depth + 1)
        return

    if isinstance(value, list):
        # ComfyUI node link, not a value
        if (
            len(value) == 2
            and isinstance(value[0], str)
            and isinstance(value[1], (int, float))
            and not isinstance(value[1], bool)
        ):
            return
        for v in value:
            _walk(key, v, out, depth + 1)


def _short(name):
    """Readable label for a model file name."""
    return os.path.splitext(os.path.basename(str(name).replace("\\", "/")))[0]


class QM_Order:
    def __init__(self, queue):
        self.queue = queue  # QM_Queue
        self.options = queue.queue_manager.options
        # videos that already got a text encoder job in this session: if the cache was not
        # written after all (error, cache turned off), they run inline instead of looping
        self.bundled = set()

    # =====================================================================
    # Submit order (FIFO / LIFO)
    # =====================================================================

    def submit_order(self):
        """Current submit mode: FIFO (default) or LIFO."""
        value = self.options.get("submit_order", "FIFO")
        return "LIFO" if str(value).upper() == "LIFO" else "FIFO"

    # =====================================================================
    # Model signature
    # =====================================================================

    def signature(self, prompt_json):
        """Return (heavy models, support models, loras) used by a stored prompt."""
        heavy, support, loras = set(), set(), set()

        try:
            item = json.loads(prompt_json)
            graph = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
        except Exception:
            return (), (), ()

        for node in graph.values():
            if not isinstance(node, dict):
                continue
            inputs = node.get("inputs")
            if not isinstance(inputs, dict):
                continue

            pairs = []
            for key, value in inputs.items():
                if isinstance(key, str):
                    _walk(key, value, pairs)

            for key, value in pairs:
                name = value.strip()
                if not name or name.lower() in EMPTY_VALUES or len(name) > 260:
                    continue

                k = key.lower()
                if "lora" in k:
                    loras.add(name)
                elif k in HEAVY_KEYS:
                    heavy.add(name)
                elif k in SUPPORT_KEYS:
                    support.add(name)

        return tuple(sorted(heavy)), tuple(sorted(support)), tuple(sorted(loras))

    def group_label(self, heavy, support, loras):
        parts = [_short(h) for h in heavy] or ["(no model)"]
        label = " + ".join(parts)
        if loras:
            label += " | %d LoRA: %s" % (len(loras), ", ".join(_short(x) for x in loras))
        if support:
            label += " | +%d" % len(support)
        return label

    # =====================================================================
    # Low level ordering helpers (always called with the native queue mutex held)
    # =====================================================================

    def _pending_ids(self):
        return [row[0] for row in read_query("SELECT id FROM queue WHERE status = 0 ORDER BY number, id")]

    def _renumber(self, ordered_ids):
        """Give the pending rows sequential numbers in the order provided.

        The block is allocated above the server's current job counter, so jobs
        queued afterwards (in FIFO mode) still land behind them, while LIFO jobs
        (negative numbers) still land in front of them.
        """
        if not ordered_ids:
            return 0

        server = PromptServer.instance
        base = max(int(server.number or 0), 0) + 1

        total = write_many(
            "UPDATE queue SET number = ? WHERE id = ? AND status = 0",
            [(base + i, db_id) for i, db_id in enumerate(ordered_ids)],
        )

        server.number = base + len(ordered_ids) - 1
        return total

    def _notify(self, payload=None):
        PromptServer.instance.queue_updated()
        PromptServer.instance.send_sync("queue-manager-queue-updated", payload or {"reordered": True})

    def invert_order(self):
        """Reverse the pending queue: the last job becomes the first one."""
        with self.queue.native_queue.mutex:
            order = self._pending_ids()
            if len(order) < 2:
                return {"moved": 0, "total": len(order), "reason": "not enough pending jobs"}

            new_order = list(reversed(order))

            self._renumber(new_order)
            get_conn().commit()
            self.queue.refresh_prefetch()

            qm_log.info("Queue inverted: %d job(s)", len(new_order))
            self._notify({"reordered": len(new_order), "inverted": True})

            return {"moved": len(new_order), "total": len(new_order)}

    def optimize_order(self):
        """Cluster pending jobs that load the same models / LoRAs.

        Groups are kept in order of first appearance (and so is the order of
        jobs inside a group), which keeps the queue close to the submit order
        and leaves the job that is about to run exactly where it is.
        """
        with self.queue.native_queue.mutex:
            items = []
            cursor = get_conn().execute("SELECT id, prompt, name FROM queue WHERE status = 0 ORDER BY number, id")
            for index, row in enumerate(cursor):
                heavy, support, loras = self.signature(row[1])
                items.append(
                    {
                        "id": row[0],
                        "index": index,
                        "heavy": heavy,
                        "sub": (support, loras),
                        "full": (heavy, support, loras),
                        # text-encoder-only jobs always stay in front of the videos they prepare
                        "te": 0 if TE_TAG in (row[2] or "") else 1,
                    }
                )

            if len(items) < 2:
                return {"reordered": 0, "total": len(items), "reason": "not enough pending jobs"}

            first_heavy, first_sub = {}, {}
            for it in items:
                first_heavy.setdefault(it["heavy"], it["index"])
                first_sub.setdefault((it["heavy"], it["sub"]), it["index"])

            ordered = sorted(
                items,
                key=lambda it: (
                    it["te"],
                    first_heavy[it["heavy"]],
                    first_sub[(it["heavy"], it["sub"])],
                    it["index"],
                ),
            )

            def switches(sequence):
                return sum(1 for a, b in zip(sequence, sequence[1:]) if a != b)

            before_full = switches([it["full"] for it in items])
            after_full = switches([it["full"] for it in ordered])
            before_heavy = switches([it["heavy"] for it in items])
            after_heavy = switches([it["heavy"] for it in ordered])

            old_order = [it["id"] for it in items]
            new_order = [it["id"] for it in ordered]

            groups = []
            for it in ordered:
                label = self.group_label(it["heavy"], *it["sub"])
                if groups and groups[-1]["label"] == label:
                    groups[-1]["jobs"] += 1
                else:
                    groups.append({"label": label, "jobs": 1})

            result = {
                "total": len(items),
                "groups": len(groups),
                "group_list": groups[:40],
                "switches_before": before_full,
                "switches_after": after_full,
                "model_loads_before": before_heavy + 1,
                "model_loads_after": after_heavy + 1,
                "reordered": 0,
            }

            if new_order == old_order:
                result["reason"] = "queue is already grouped"
                return result

            self._renumber(new_order)
            get_conn().commit()

            result["reordered"] = sum(1 for a, b in zip(old_order, new_order) if a != b)

            if new_order[0] != old_order[0]:
                self.queue.refresh_prefetch()

            qm_log.info(
                "Queue optimised: %d job(s) in %d group(s); model loads %d -> %d",
                len(items),
                len(groups),
                result["model_loads_before"],
                result["model_loads_after"],
            )
            self._notify({"reordered": result["reordered"], "optimized": True})

            return result

    # =====================================================================
    # Auto bundle: text encoders first (called with the native queue mutex held)
    # =====================================================================

    def bundle_options(self):
        get = self.options.get
        enabled = bool(get("auto_bundle", BUNDLE_DEFAULTS["auto_bundle"]))
        try:
            low = max(1, int(get("auto_bundle_min", BUNDLE_DEFAULTS["auto_bundle_min"])))
            high = max(low, int(get("auto_bundle_max", BUNDLE_DEFAULTS["auto_bundle_max"])))
        except (TypeError, ValueError):
            low, high = BUNDLE_DEFAULTS["auto_bundle_min"], BUNDLE_DEFAULTS["auto_bundle_max"]
        return enabled, low, high

    def prepare_bundle(self):
        """Insert text-encoder-only jobs in front of the queue head when it pays off.

        Fires only when the head is a video whose text encoder output is not cached (nor
        already prepared by a pending text-encoder job) and at least `auto_bundle_min`
        consecutive pending jobs with the head's video model are in the same situation.
        Existing jobs are never moved. Returns the number of jobs inserted.
        """
        enabled, low, high = self.bundle_options()
        if not enabled or os.environ.get("REVIEW_COND_CACHE", "1") == "0":
            return 0
        api = cond_cache_api()
        if api is None:
            return 0
        cache_key, cache_dir = api

        rows = read_query(
            "SELECT number, prompt, name FROM queue WHERE status = 0 ORDER BY number, id LIMIT ?", (BUNDLE_SCAN,)
        )
        if len(rows) < low:
            return 0

        try:
            folder = cache_dir()
        except Exception:
            return 0

        def keys_of(graph):
            out = []
            for nid in cache_nodes(graph):
                try:
                    out.append(cache_key(graph, nid))
                except Exception:
                    out.append("")
            return out

        def cached(keys):
            return all(k and os.path.isfile(os.path.join(folder, k + ".pt")) for k in keys)

        head_item, head_graph = _item_graph(rows[0][1])
        if head_item is None or is_te_only(head_item, head_graph, rows[0][2]) or head_item[1] in self.bundled:
            return 0
        head_keys = keys_of(head_graph)
        if not head_keys or cached(head_keys):
            return 0

        # keys already being prepared by pending text-encoder jobs (ours or a script's)
        planned = set()
        for row in rows:
            if TE_TAG in (row[2] or ""):
                _item, graph = _item_graph(row[1])
                planned.update(k for k in keys_of(graph) if k)
        if all(k in planned for k in head_keys):
            return 0

        model = self.signature(rows[0][1])[0]
        batch = []
        for row in rows:
            item, graph = _item_graph(row[1])
            if item is None:
                break
            if is_te_only(item, graph, row[2]):
                continue
            if self.signature(row[1])[0] != model:
                break
            keys = keys_of(graph)
            if not keys:
                break
            if cached(keys) or all(k in planned for k in keys) or item[1] in self.bundled:
                continue
            batch.append((item, graph, row[2]))
            if len(batch) >= high:
                break

        if len(batch) < low:
            return 0

        head_number = rows[0][0]
        step = 1.0 / (len(batch) + 1)
        values = []
        for i, (item, graph, name) in enumerate(batch):
            te_graph, outputs = te_only_graph(graph)
            extra = copy.deepcopy(item[3]) if len(item) > 3 and isinstance(item[3], dict) else {}
            extra.pop("extra_pnginfo", None)  # the GUI workflow is not needed to run a text encoder
            te_name = ((name or "job") + TE_TAG)[:500]
            extra["queue_manager"] = {"name": te_name, "workflow_id": TE_WORKFLOW_ID, "te_bundle_for": item[1]}
            number = head_number - 1 + step * (i + 1)
            prompt_id = str(uuid.uuid4())
            te_item = [number, prompt_id, te_graph, extra, outputs]
            if len(item) > 5:
                te_item.append(item[5])
            values.append((prompt_id, number, te_name, TE_WORKFLOW_ID, json.dumps(te_item)))

        self.bundled.update(item[1] for item, _graph, _name in batch)
        write_many("INSERT INTO queue (prompt_id, number, name, workflow_id, prompt) VALUES (?, ?, ?, ?, ?)", values)
        qm_log.info(
            "Auto bundle: %d text encoder job(s) queued before %d video(s) (%s)",
            len(values),
            len(values),
            ", ".join(_short(m) for m in model) or "(no model)",
        )
        self._notify({"bundled": len(values)})
        return len(values)
