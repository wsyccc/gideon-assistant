# -*- coding: utf-8 -*-
"""Face-inference worker: runs ONLY inside the dedicated face venv (`bin/gideon-face-venv`, Python 3.13 + onnxruntime + insightface),
the sole exception entry point to `runtime.venv-only`; spawned on demand by `gideon.face.engine` and exits when done. Never resident, never imports gideon.

Protocol: one JSON on stdin, one JSON on stdout.
- `{"op": "embed", "model_root": dir, "images": [path…], "crop_dir": dir|null, "det_size": 640}`
  -> `{"ok": true, "images": [{"path", "w", "h", "faces": [{"bbox": [x1,y1,x2,y2], "score", "emb": [512], "crop": path|null}]} | {"path", "error"}]}`
- `{"op": "cluster", "embs": [[512]…], "sim": 0.5}` -> `{"ok": true, "labels": [int…]}` (greedy: merge by centroid cosine, pure numpy)
- `{"op": "montage", "crops": [[path…]…], "out_dir": dir}` -> `{"ok": true, "files": [path|null…]}` (one horizontal strip per cluster)
Model buffalo_s (det_500m + w600k_mbf, ~16MB); only the detection + recognition modules are loaded; CPU inference.
"""
import json
import os
import sys

MODEL = "buffalo_s"


def _app(model_root, det_size):
    from insightface.app import FaceAnalysis
    app = FaceAnalysis(name=MODEL, root=model_root, allowed_modules=["detection", "recognition"],
                       providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(det_size, det_size))
    return app


def embed(req):
    import cv2
    app = _app(req["model_root"], int(req.get("det_size") or 640))
    crop_dir = req.get("crop_dir")
    out = []
    for n, path in enumerate(req["images"]):
        img = cv2.imread(path)
        if img is None:
            out.append({"path": path, "error": "unreadable (unsupported format or corrupt image)"})
            continue
        h, w = img.shape[:2]
        faces = []
        for k, f in enumerate(app.get(img)):
            x1, y1, x2, y2 = [float(v) for v in f.bbox]
            crop = None
            if crop_dir:
                pad = 0.25 * max(x2 - x1, y2 - y1)
                c = img[max(0, int(y1 - pad)):min(h, int(y2 + pad)), max(0, int(x1 - pad)):min(w, int(x2 + pad))]
                if c.size:
                    crop = os.path.join(crop_dir, f"{n}-{k}.jpg")
                    cv2.imwrite(crop, cv2.resize(c, (112, 112)))
            faces.append({"bbox": [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)],
                          "score": round(float(f.det_score), 4),
                          "emb": [round(float(v), 5) for v in f.normed_embedding], "crop": crop})
        out.append({"path": path, "w": int(w), "h": int(h), "faces": faces})
    return {"ok": True, "images": out}


def cluster(req):
    import numpy as np
    sim = float(req.get("sim") or 0.5)
    labels, cents = [], []
    for v in np.asarray(req["embs"], dtype=np.float32):
        if cents:
            c = np.asarray(cents)
            s = (c @ v) / (np.linalg.norm(c, axis=1) * (np.linalg.norm(v) or 1.0))
            j = int(np.argmax(s))
            if s[j] >= sim:
                cents[j] = cents[j] + v
                labels.append(j)
                continue
        cents.append(v.copy())
        labels.append(len(cents) - 1)
    return {"ok": True, "labels": labels}


def montage(req):
    import cv2
    files = []
    os.makedirs(req["out_dir"], exist_ok=True)
    for i, crops in enumerate(req["crops"]):
        imgs = [cv2.imread(p) for p in crops]
        imgs = [cv2.resize(m, (112, 112)) for m in imgs if m is not None]
        if not imgs:
            files.append(None)
            continue
        path = os.path.join(req["out_dir"], f"cluster-{i + 1}.jpg")
        cv2.imwrite(path, cv2.hconcat(imgs))
        files.append(path)
    return {"ok": True, "files": files}


OPS = {"embed": embed, "cluster": cluster, "montage": montage}


def main():
    # stdout must carry only the final JSON: insightface prints while loading / downloading missing models, and C layers such as onnxruntime may write to fd 1 directly.
    # Duplicate the real stdout for the result, then point both fd 1 and sys.stdout at stderr so anything printed meanwhile goes to stderr.
    out = os.fdopen(os.dup(1), "w")
    sys.stdout.flush()
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    try:
        req = json.load(sys.stdin)
        op = OPS.get(req.get("op"))
        if op is None:
            res, rc = {"ok": False, "error": f"unknown op: {req.get('op')}"}, 2
        else:
            res, rc = op(req), 0
    except Exception as e:      # protocol: stdout is always JSON, errors included (engine maps it to FaceUnavailable)
        res, rc = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}, 1
    json.dump(res, out)
    out.flush()
    return rc


if __name__ == "__main__":
    sys.exit(main())
