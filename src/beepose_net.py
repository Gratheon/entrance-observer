"""Top-down bee pose network: one crop per detected bee -> 13 keypoints.

This file is duplicated in entrance-observer (src/beepose_net.py) so the device
needs nothing but torch and torchvision. Keep both copies identical.
"""
import torch
import torch.nn.functional as F
from torch import nn
from torchvision.models import resnet18

KEYPOINTS = [
    "head", "thorax", "abdomen", "antenna-left", "antenna-right",
    "fore-leg-left", "fore-leg-right", "mid-leg-left", "mid-leg-right",
    "hind-leg-left", "hind-leg-right", "wing-left", "wing-right",
]
CROP_SIZE = 128
STRIDE = 4
# Detector boxes hug the body and cut off legs and antennae, so crops are wider.
CROP_SCALE = 2.0
MIN_CROP_SIDE = 48.0


def _conv(inp, out):
    return nn.Sequential(nn.Conv2d(inp, out, 3, padding=1, bias=False), nn.BatchNorm2d(out), nn.ReLU(inplace=True))


class BeePoseNet(nn.Module):
    def __init__(self, pretrained=False, width=96):
        super().__init__()
        r = resnet18(weights="IMAGENET1K_V1" if pretrained else None)
        self.stem = nn.Sequential(r.conv1, r.bn1, r.relu)  # stride 2
        self.layer1 = nn.Sequential(r.maxpool, r.layer1)  # stride 4, 64 ch
        self.layer2 = r.layer2  # stride 8, 128 ch
        self.layer3 = r.layer3  # stride 16, 256 ch
        self.lat3 = nn.Conv2d(256, width, 1)
        self.lat2 = nn.Conv2d(128, width, 1)
        self.lat1 = nn.Conv2d(64, width, 1)
        self.fuse2 = _conv(width, width)
        self.fuse1 = nn.Sequential(_conv(width, width), _conv(width, width))
        self.head = nn.Conv2d(width, len(KEYPOINTS), 1)
        nn.init.constant_(self.head.bias, -4.0)
        self.register_buffer("mean", torch.tensor([0.485, 0.456, 0.406]).view(1, 3, 1, 1))
        self.register_buffer("std", torch.tensor([0.229, 0.224, 0.225]).view(1, 3, 1, 1))

    def forward(self, x):
        """x: RGB crops in 0..1, (N, 3, 128, 128). Returns heatmap logits (N, 13, 32, 32)."""
        c1 = self.layer1(self.stem((x - self.mean) / self.std))
        c2 = self.layer2(c1)
        c3 = self.layer3(c2)
        p2 = self.fuse2(self.lat2(c2) + F.interpolate(self.lat3(c3), scale_factor=2.0, mode="nearest"))
        p1 = self.fuse1(self.lat1(c1) + F.interpolate(p2, scale_factor=2.0, mode="nearest"))
        return self.head(p1)


def crop_sides(boxes):
    """boxes: (N, 4) xyxy -> centres (N, 2) and square crop sides (N,)."""
    centres = (boxes[:, :2] + boxes[:, 2:]) / 2
    sides = ((boxes[:, 2:] - boxes[:, :2]).amax(1) * CROP_SCALE).clamp(min=MIN_CROP_SIDE)
    return centres, sides


def sample_crops(image, centres, axes, size=CROP_SIZE):
    """Bilinear crops from one shared image (1, 3, H, W) or one image per crop (N, 3, H, W).

    axes: (N, 2, 2), columns map crop units (-1..1) to image pixels, which also
    lets training apply rotation, flip and scale in the same sampling step.
    """
    n, (h, w) = len(centres), image.shape[-2:]
    t = (torch.arange(size, device=image.device, dtype=image.dtype) + 0.5) / size * 2 - 1
    gy, gx = torch.meshgrid(t, t, indexing="ij")
    unit = torch.stack([gx, gy], -1).view(1, -1, 2)
    pts = unit @ axes.transpose(1, 2) + centres[:, None]
    grid = (pts + 0.5) / torch.tensor([w, h], device=image.device, dtype=image.dtype) * 2 - 1
    if len(image) == n:
        return F.grid_sample(image, grid.view(n, size, size, 2), align_corners=False, padding_mode="zeros")
    out = F.grid_sample(image, grid.view(1, n * size, size, 2), align_corners=False, padding_mode="zeros")
    return out.view(3, n, size, size).permute(1, 0, 2, 3)


def decode(logits, centres, sides):
    """Heatmaps -> (N, 13, 3) array of image x, y and confidence."""
    n, k, h, w = logits.shape
    p = logits.float().sigmoid()
    conf, idx = p.view(n, k, -1).max(-1)
    px, py = idx % w, idx // w
    # Local centre of mass around the peak gives sub-cell precision.
    off = torch.arange(-2, 3, device=p.device)
    yy = (py[..., None] + off).clamp(0, h - 1)
    xx = (px[..., None] + off).clamp(0, w - 1)
    flat = (yy[..., :, None] * w + xx[..., None, :]).view(n, k, -1)
    win = p.view(n, k, -1).gather(2, flat).view(n, k, 5, 5)
    total = win.sum((-1, -2)).clamp(min=1e-6)
    x = (win.sum(-2) * xx).sum(-1) / total
    y = (win.sum(-1) * yy).sum(-1) / total
    unit = torch.stack([(x + 0.5) / w, (y + 0.5) / h], -1) * 2 - 1
    xy = unit * (sides / 2)[:, None, None] + centres[:, None]
    return torch.cat([xy, conf[..., None]], -1)


@torch.inference_mode()
def predict(model, image, boxes):
    """image: (1, 3, H, W) RGB 0..1; boxes: (N, 4) xyxy in pixels, same device."""
    centres, sides = crop_sides(boxes)
    axes = torch.diag_embed((sides / 2)[:, None].expand(-1, 2))
    return decode(model(sample_crops(image, centres, axes)), centres, sides)
