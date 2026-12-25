"""Odamning umumiy ko'rinishi (kiyim, gavda) bo'yicha vektor — "O'xshashlarini top" uchun.

Model: SOLIDER-REID Swin-Base, MSMT17 da o'qitilgan (https://github.com/tinyvision/SOLIDER-REID,
MIT, Copyright (c) 2021 heshuting555). Quyidagi tarmoq — o'sha repo tarmog'ining faqat hisoblash
(inference) qismi; vazn nomlari asl fayldagidek. Vaznlar: app/models/person_search.pt (fp16).
"""
from __future__ import annotations

import cv2
import numpy as np
import torch
import torch.nn.functional as F
from torch import nn

from app.shared.paths import resolve_model_path

MODEL_PATH = "app/models/person_search.pt"
SIZE = (128, 384)                       # eni, bo'yi — model shu o'lchamda o'qitilgan
_WIN = 7
_SEMANTIC = 0.2                         # SOLIDER: ko'rinish/ma'no muvozanati (ReID uchun 0.2)


def model_file():
    return resolve_model_path(MODEL_PATH)


def _windows(x: torch.Tensor) -> torch.Tensor:
    b, h, w, c = x.shape
    return x.view(b, h // _WIN, _WIN, w // _WIN, _WIN, c).permute(0, 1, 3, 2, 4, 5).reshape(-1, _WIN * _WIN, c)


class _WindowAttention(nn.Module):
    def __init__(self, dim: int, heads: int):
        super().__init__()
        self.heads = heads
        self.scale = (dim // heads) ** -0.5
        n = 2 * _WIN - 1
        self.relative_position_bias_table = nn.Parameter(torch.zeros(n * n, heads))
        seq = (torch.arange(0, n * _WIN, n)[:, None] + torch.arange(_WIN)[None]).reshape(1, -1)
        self.register_buffer("relative_position_index", (seq + seq.T).flip(1).contiguous())
        self.qkv = nn.Linear(dim, dim * 3)
        self.proj = nn.Linear(dim, dim)

    def forward(self, x, mask):
        b, n, c = x.shape
        q, k, v = self.qkv(x).reshape(b, n, 3, self.heads, c // self.heads).permute(2, 0, 3, 1, 4)
        attn = (q * self.scale) @ k.transpose(-2, -1)
        bias = self.relative_position_bias_table[self.relative_position_index.view(-1)].view(n, n, -1)
        attn = attn + bias.permute(2, 0, 1)[None]
        if mask is not None:
            nw = mask.shape[0]
            attn = (attn.view(b // nw, nw, self.heads, n, n) + mask[None, :, None]).view(b, self.heads, n, n)
        return self.proj((attn.softmax(-1) @ v).transpose(1, 2).reshape(b, n, c))


class _ShiftWindow(nn.Module):
    def __init__(self, dim: int, heads: int, shift: int):
        super().__init__()
        self.shift = shift
        self.w_msa = _WindowAttention(dim, heads)

    def forward(self, x, h: int, w: int):
        b, _, c = x.shape
        ph, pw = h + (-h) % _WIN, w + (-w) % _WIN
        x = F.pad(x.view(b, h, w, c), (0, 0, 0, pw - w, 0, ph - h))
        mask = None
        if self.shift:
            x = torch.roll(x, (-self.shift, -self.shift), (1, 2))
            area = torch.zeros((1, ph, pw, 1), device=x.device)
            cuts = (slice(0, -_WIN), slice(-_WIN, -self.shift), slice(-self.shift, None))
            for i, sh in enumerate(cuts):
                for j, sw in enumerate(cuts):
                    area[:, sh, sw] = i * 3 + j
            area = _windows(area).squeeze(-1)
            mask = ((area[:, None] != area[:, :, None]).to(x.dtype)) * -100.0
        y = self.w_msa(_windows(x), mask)
        y = y.view(b, ph // _WIN, pw // _WIN, _WIN, _WIN, c).permute(0, 1, 3, 2, 4, 5).reshape(b, ph, pw, c)
        if self.shift:
            y = torch.roll(y, (self.shift, self.shift), (1, 2))
        return y[:, :h, :w].reshape(b, h * w, c)


class _FFN(nn.Module):
    def __init__(self, dim: int):
        super().__init__()
        self.layers = nn.Sequential(nn.Sequential(nn.Linear(dim, dim * 4), nn.GELU()), nn.Linear(dim * 4, dim))

    def forward(self, x):
        return self.layers(x)


class _Block(nn.Module):
    def __init__(self, dim: int, heads: int, shift: int):
        super().__init__()
        self.norm1 = nn.LayerNorm(dim)
        self.attn = _ShiftWindow(dim, heads, shift)
        self.norm2 = nn.LayerNorm(dim)
        self.ffn = _FFN(dim)

    def forward(self, x, h, w):
        x = x + self.attn(self.norm1(x), h, w)
        return x + self.ffn(self.norm2(x))


class _Merge(nn.Module):
    def __init__(self, dim: int):
        super().__init__()
        self.norm = nn.LayerNorm(dim * 4)
        self.reduction = nn.Linear(dim * 4, dim * 2, bias=False)

    def forward(self, x, h, w):
        b, _, c = x.shape
        x = x.view(b, h, w, c).permute(0, 3, 1, 2)
        x = F.unfold(F.pad(x, (0, w % 2, 0, h % 2)), 2, stride=2).transpose(1, 2)
        return self.reduction(self.norm(x)), (h + 1) // 2, (w + 1) // 2


class _Stage(nn.Module):
    def __init__(self, dim: int, heads: int, depth: int, last: bool):
        super().__init__()
        self.blocks = nn.ModuleList(_Block(dim, heads, _WIN // 2 if i % 2 else 0) for i in range(depth))
        self.downsample = None if last else _Merge(dim)


class _PatchEmbed(nn.Module):
    def __init__(self, dim: int):
        super().__init__()
        self.projection = nn.Conv2d(3, dim, 4, 4)
        self.norm = nn.LayerNorm(dim)


class PersonNet(nn.Module):
    def __init__(self, dim: int = 128, depths=(2, 2, 18, 2), heads=(4, 8, 16, 32)):
        super().__init__()
        self.patch_embed = _PatchEmbed(dim)
        last = len(depths) - 1
        self.stages = nn.ModuleList(_Stage(dim * 2 ** i, heads[i], d, i == last) for i, d in enumerate(depths))
        outs = [dim * 2 ** min(i + 1, last) for i in range(len(depths))]
        self.semantic_embed_w = nn.ModuleList(nn.Linear(2, c) for c in outs)
        self.semantic_embed_b = nn.ModuleList(nn.Linear(2, c) for c in outs)
        self.norm3 = nn.LayerNorm(outs[-1])

    def forward(self, x):
        x = self.patch_embed.projection(x)
        h, w = x.shape[-2:]
        x = self.patch_embed.norm(x.flatten(2).transpose(1, 2))
        sem = x.new_tensor([[_SEMANTIC, 1 - _SEMANTIC]])
        for i, stage in enumerate(self.stages):
            for block in stage.blocks:
                x = block(x, h, w)
            if stage.downsample is None:
                break                       # oxirgi bosqich natijasi — semantik qatlamdan oldingisi
            x, h, w = stage.downsample(x, h, w)
            x = x * F.softplus(self.semantic_embed_w[i](sem))[:, None] + self.semantic_embed_b[i](sem)[:, None]
        return self.norm3(x).mean(1)


class PersonEmbedder:
    """Kesimlar → birlik uzunlikdagi vektorlar. Bitta thread'dan chaqiriladi."""

    BATCH = 16                              # kameralar AI'si bilan video xotirani talashmasin

    def __init__(self, path=None, use_gpu: bool = True):
        net = PersonNet()
        state = torch.load(str(path or model_file()), map_location="cpu", weights_only=True)
        net.load_state_dict(state)
        self.device = "cuda" if use_gpu and torch.cuda.is_available() else "cpu"
        self.net = net.eval()
        self._place(self.device)

    def _place(self, device: str) -> None:
        self.device = device
        self.net.to(device=device, dtype=torch.float16 if device == "cuda" else torch.float32)

    def embed(self, crops: list[np.ndarray]) -> np.ndarray:
        out = []
        for k in range(0, len(crops), self.BATCH):
            x = np.stack([cv2.resize(c, SIZE)[:, :, ::-1] for c in crops[k:k + self.BATCH]])
            x = torch.from_numpy(((x.astype(np.float32) / 255 - 0.5) / 0.5).transpose(0, 3, 1, 2).copy())
            try:
                f = self._run(x)
            except torch.cuda.OutOfMemoryError:
                # Video xotira kameralar bilan band — qidiruv sekinroq, lekin CPU'da davom etadi
                self._place("cpu")
                torch.cuda.empty_cache()
                f = self._run(x)
            out.append(f)
        v = np.concatenate(out) if out else np.zeros((0, 1024), np.float32)
        return v / (np.linalg.norm(v, axis=1, keepdims=True) + 1e-9)

    @torch.inference_mode()
    def _run(self, x: torch.Tensor) -> np.ndarray:
        x = x.to(self.device, dtype=next(self.net.parameters()).dtype)
        return (self.net(x) + self.net(x.flip(3))).float().cpu().numpy()

    def close(self) -> None:
        on_gpu = self.device == "cuda"
        self.net = None
        if on_gpu:
            torch.cuda.empty_cache()
