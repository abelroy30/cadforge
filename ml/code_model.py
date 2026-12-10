#!/usr/bin/env python3
"""Code-first CAD model — tier 1 scaffold (see docs/CODE_MODEL_PLAN.md).

A small encoder–decoder transformer whose vocabulary IS the op program, not
English prose about a picture. It reads a CAD spec as code and emits the op
sequence that builds it:

    in :  part gear teeth=24 module=2 thick=12 bore=8
    out:  extrude polygon | hole circle | hole_pattern circle

Training data, richest first:
  1. any real program.json found under the CAD DB and data/ (gold, rare),
  2. synthetic parameter sweeps of the three planner families the Rust
     engine already implements (gear / plate / chassis) — exact labels,
     unlimited samples, no GPU needed.

Usage:
    python ml/code_model.py train            # train + eval, save checkpoint
    python ml/code_model.py predict "24 teeth module 2 spur gear"
    python ml/code_model.py predict --json '{"kind":"part","teeth":24,...}'

Checkpoint: models/code_model/code_model.pt + vocab.json
Env:       CADFORGE_CODE_MODEL=<path> to override the checkpoint location.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import sys
from pathlib import Path

import torch
import torch.nn as nn
import torch.nn.functional as F

REPO = Path(__file__).resolve().parents[1]
CKPT_DIR = Path(os.environ.get("CADFORGE_CODE_MODEL", REPO / "models" / "code_model"))
DB_ROOT = Path(os.environ.get("CADFORGE_DB", r"E:\CAD_DATABASE"))

# The op vocabulary mirrors src/ops.rs. Profiles and value kinds ride along.
OP_TOKENS = [
    "extrude", "hole", "hole_pattern", "fillet", "revolve", "chamfer",
    "mirror", "flange", "equation",
]
PROFILE_TOKENS = ["polygon", "circle"]
SPEC_TOKENS = ["part", "assembly", "gear", "plate", "chassis"]
NUM_BUCKETS = ["n_small", "n_mid", "n_large"]  # value bucket placeholders

PAD, BOS, EOS, UNK = "<pad>", "<bos>", "<eos>", "<unk>"
SPECIALS = [PAD, BOS, EOS, UNK]


class Vocab:
    def __init__(self):
        self.itos = list(SPECIALS) + SPEC_TOKENS + OP_TOKENS + PROFILE_TOKENS + NUM_BUCKETS
        self.toks = {t: i for i, t in enumerate(self.itos)}

    def __len__(self):
        return len(self.itos)

    def id(self, t):
        return self.toks.get(t, self.toks[UNK])

    def save(self, path: Path):
        path.write_text(json.dumps(self.itos))

    @classmethod
    def load(cls, path: Path):
        v = cls()
        v.itos = json.loads(path.read_text())
        v.toks = {t: i for i, t in enumerate(v.itos)}
        return v


# ---------------------------------------------------------------- data ------

def program_tokens(kind: str, family: str, params: dict) -> list[str]:
    """The op sequence a program for this family builds — the label."""
    toks = []
    if family == "gear":
        toks += ["extrude", "polygon", "hole", "circle", "hole_pattern", "circle"]
    elif family == "chassis":
        n_wheels = params.get("wheel_count", 4)
        toks += ["extrude", "polygon", "hole_pattern", "circle"]
        toks += ["extrude", "circle"] * max(1, min(4, n_wheels))
    else:  # plate
        toks += ["extrude", "polygon", "hole", "circle"]
    if kind == "assembly":
        toks = ["mirror"] + toks
    return toks


def spec_tokens(kind: str, family: str, params: dict) -> list[str]:
    toks = ["part" if kind == "part" else "assembly", family]
    for v in params.values():
        if isinstance(v, (int, float)):
            toks.append("n_small" if v < 20 else ("n_mid" if v < 100 else "n_large"))
    return toks


def synthetic_samples(rng: random.Random, n: int):
    """Parameter sweeps of the three planner families — exact labels."""
    out = []
    for _ in range(n):
        family = rng.choice(["gear", "plate", "chassis"])
        kind = "part"
        if family == "gear":
            p = {"teeth": rng.randint(6, 60), "module": rng.choice([0.5, 1, 1.5, 2, 2.5, 3]),
                 "thick": rng.randint(3, 60), "bore": rng.choice([4, 5, 6.6, 8, 10])}
        elif family == "chassis":
            kind = rng.choice(["part", "assembly"])
            p = {"length": rng.randint(60, 400), "width": rng.randint(40, 300),
                 "thick": rng.randint(3, 12), "wheel_count": rng.choice([3, 4]),
                 "wheel_d": rng.randint(20, 120)}
        else:
            p = {"length": rng.randint(10, 300), "width": rng.randint(10, 200),
                 "thick": rng.randint(1, 60), "hole": rng.choice([3.4, 4.5, 5.5, 6.6, 8])}
        out.append((spec_tokens(kind, family, p), program_tokens(kind, family, p)))
    return out


def real_samples():
    """Any program.json on the machine, read as code (the gold tier)."""
    out = []
    roots = [DB_ROOT, REPO / "data"]
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("program.json"):
            try:
                prog = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            ops = prog.get("ops") or []
            toks = []
            for op in ops:
                name = str(op.get("op") or op.get("kind") or "").lower().replace("-", "_")
                if name in OP_TOKENS:
                    toks.append(name)
                    prof = str(op.get("profile", {}).get("type", "")).lower() if isinstance(op.get("profile"), dict) else ""
                    if prof in PROFILE_TOKENS:
                        toks.append(prof)
            if toks:
                out.append((["part"] + toks[:12], toks[:12]))
    return out


def encode(seqs, vocab: Vocab, max_len: int):
    ids = []
    for s in seqs:
        row = [vocab.id(BOS)] + [vocab.id(t) for t in s[:max_len]] + [vocab.id(EOS)]
        ids.append(row)
    width = max((len(r) for r in ids), default=1)
    batch = torch.full((len(ids), width), vocab.id(PAD), dtype=torch.long)
    # src_key_padding_mask semantics: True = this position is padding.
    mask = torch.ones((len(ids), width), dtype=torch.bool)
    for i, row in enumerate(ids):
        batch[i, :len(row)] = torch.tensor(row)
        mask[i, :len(row)] = False
    return batch, mask


# --------------------------------------------------------------- model ------

class SmallTransformer(nn.Module):
    """d_model 128, 3 layers, 4 heads — ~1.5 M params. CPU-trainable."""

    def __init__(self, vocab_size: int, d=128, layers=3, heads=4, max_len=32):
        super().__init__()
        self.d, self.max_len = d, max_len
        self.tok = nn.Embedding(vocab_size, d)
        self.pos = nn.Parameter(torch.randn(1, max_len, d) * 0.02)
        layer = nn.TransformerEncoderLayer(d, heads, d * 4, batch_first=True, dropout=0.1)
        self.enc = nn.TransformerEncoder(layer, layers)
        self.dec = nn.TransformerDecoder(
            nn.TransformerDecoderLayer(d, heads, d * 4, batch_first=True, dropout=0.1), layers)
        self.out = nn.Linear(d, vocab_size)

    def forward(self, src, src_mask, tgt, tgt_mask):
        # src_mask is a padding mask: it goes to src_key_padding_mask, not the
        # encoder's causal-mask slot (positional second arg) — that one wants [L,L].
        memory = self.enc(self.tok(src) + self.pos[:, :src.size(1)],
                          src_key_padding_mask=src_mask)
        # PAD is token 0 (SPECIALS[0]); mask the memory by the *source* padding,
        # not the target's — a 1-token decode would otherwise blow the shape.
        dec_out = self.dec(self.tok(tgt) + self.pos[:, :tgt.size(1)], memory,
                           tgt_mask=nn.Transformer.generate_square_subsequent_mask(tgt.size(1)),
                           memory_key_padding_mask=(src == 0))
        return self.out(dec_out)


def accuracy(model, vocab, samples, device, batch=128):
    """Batched exact-match / sequence-F1 over the op sequences."""
    exact = token_f1 = 0
    n = 0
    for i in range(0, len(samples), batch):
        chunk = samples[i:i + batch]
        src, smask = encode([s[0] for s in chunk], vocab, model.max_len)
        tgt, _ = encode([s[1] for s in chunk], vocab, model.max_len)
        with torch.no_grad():
            pred = model(src.to(device), smask.to(device), tgt[:, :-1].to(device), None)
            pred = pred.argmax(-1).cpu()
        for r, (_, tgt_seq) in enumerate(chunk):
            k = len(tgt_seq)  # program tokens; row = [BOS] + k + [EOS]
            p = pred[r, :k]
            gold = tgt[r, 1:k + 1]
            exact += int(torch.equal(p, gold))
            token_f1 += (p == gold).sum().item() / max(1, k)
            n += 1
    return exact / max(1, n), token_f1 / max(1, n)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    tr = sub.add_parser("train")
    tr.add_argument("--epochs", type=int, default=20)
    tr.add_argument("--samples", type=int, default=4000)
    tr.add_argument("--batch", type=int, default=128)
    pr = sub.add_parser("predict")
    pr.add_argument("spec", help="prompt text or JSON spec")
    args = ap.parse_args()

    device = "cuda" if torch.cuda.is_available() else "cpu"
    if device == "cuda":
        # TF32 + SDPA on the tensor cores: the 3070's fast path for fp32 math.
        torch.set_float32_matmul_precision("high")
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
    rng = random.Random(7)
    torch.manual_seed(7)

    if args.cmd == "train":
        data = synthetic_samples(rng, args.samples) + real_samples()
        rng.shuffle(data)
        cut = max(1, int(len(data) * 0.85))
        train_set, val_set = data[:cut], data[cut:]
        vocab = Vocab()
        model = SmallTransformer(len(vocab)).to(device)
        n_params = sum(p.numel() for p in model.parameters())
        print(f"training on {device} ({torch.cuda.get_device_name(0) if device == 'cuda' else 'cpu'}), "
              f"{n_params/1e6:.1f} M params, {len(train_set)} samples, batch {args.batch}", flush=True)
        opt = torch.optim.AdamW(model.parameters(), lr=1.5e-4, weight_decay=1e-2)
        best_val, best_state = 0.0, None

        idx = torch.randperm(len(train_set))
        for epoch in range(1, args.epochs + 1):
            model.train()
            total = 0.0
            for start in range(0, len(idx), args.batch):
                batch_idx = idx[start:start + args.batch]
                src_seqs = [train_set[i][0] for i in batch_idx.tolist()]
                tgt_seqs = [train_set[i][1] for i in batch_idx.tolist()]
                src, smask = encode(src_seqs, vocab, model.max_len)
                tgt, _ = encode(tgt_seqs, vocab, model.max_len)
                src, smask, tgt = src.to(device), smask.to(device), tgt.to(device)
                logits = model(src, smask, tgt[:, :-1], None)
                loss = F.cross_entropy(logits.reshape(-1, len(vocab)), tgt[:, 1:].reshape(-1),
                                       ignore_index=vocab.id(PAD))
                opt.zero_grad(set_to_none=True)
                loss.backward()
                opt.step()
                total += loss.item()
            if epoch % 5 == 0 or epoch == args.epochs:
                tr_ex, _ = accuracy(model, vocab, train_set[:300], device)
                va_ex, va_f1 = accuracy(model, vocab, val_set, device)
                # This model is small and the loss is noisy: keep the best-val
                # weights, never the last-epoch ones.
                if va_ex > best_val:
                    best_val = va_ex
                    best_state = {k: v.detach().cpu().clone() for k, v in model.state_dict().items()}
                print(f"epoch {epoch:3d}  loss {total/len(train_set):.4f}  "
                      f"train exact {tr_ex:.2f}  val exact {va_ex:.2f}  val seq-F1 {va_f1:.2f}",
                      flush=True)
            idx = idx[torch.randperm(len(idx))]

        if best_state is not None:
            model.load_state_dict(best_state)
            print(f"best-val checkpoint restored (val exact {best_val:.2f})")

        CKPT_DIR.mkdir(parents=True, exist_ok=True)
        torch.save(model.state_dict(), CKPT_DIR / "code_model.pt")
        vocab.save(CKPT_DIR / "vocab.json")
        print(f"saved {CKPT_DIR/'code_model.pt'} and vocab.json")

    else:  # predict
        ckpt, vocab_path = CKPT_DIR / "code_model.pt", CKPT_DIR / "vocab.json"
        if not ckpt.exists():
            print("no checkpoint — run `python ml/code_model.py train` first", file=sys.stderr)
            sys.exit(2)
        vocab = Vocab.load(vocab_path)
        model = SmallTransformer(len(vocab)).to(device)
        model.load_state_dict(torch.load(ckpt, map_location=device))
        model.eval()

        spec = args.spec.strip()
        if spec.startswith("{"):
            try:
                d = json.loads(spec)
                family = ("gear" if "teeth" in d else "chassis" if "wheel_count" in d else "plate")
                src_seq = spec_tokens(d.get("kind", "part"), family, d)
            except Exception:
                src_seq = ["part", "plate"]
        else:
            low = spec.lower()
            family = "gear" if "gear" in low else "chassis" if any(
                w in low for w in ("robot", "chassis", "wheel", "rover")) else "plate"
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", low)]
            params = {"teeth": nums[0]} if family == "gear" and nums else {"length": nums[0]} if nums else {}
            src_seq = spec_tokens("part", family, params)

        src, smask = encode([src_seq], vocab, model.max_len)
        with torch.no_grad():
            gen = [vocab.id(BOS)]
            for _ in range(8):
                tgt, _ = encode([gen], vocab, model.max_len)
                logits = model(src.to(device), smask.to(device),
                               torch.tensor([gen], device=device), None)
                nxt = logits[0, -1].argmax().item()
                gen.append(nxt)
                if nxt == vocab.id(EOS):
                    break
        names = [vocab.itos[i] for i in gen[1:-1] if i not in (vocab.id(PAD), vocab.id(BOS), vocab.id(EOS))]
        print(" ".join(names) if names else "(empty program)")


if __name__ == "__main__":
    main()