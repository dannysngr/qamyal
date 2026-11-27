"""Перекраска голоса RVC: модель, обученная на одном человеке, делает чужую речь его голосом.

Код моделей — из Applio (AI Hispano, лицензия MIT, LICENSE рядом): algorithm/ (синтезатор) и rmvpe.py (высота голоса).
Без librosa, faiss, scipy и transformers: банк мел-фильтров — torchaudio (melbank.py), ContentVec — модель HuBERT
из torchaudio с весами из pytorch_model.bin, поиск по индексу — torch по признакам обучения (*.npy).
Ход одной фразы — как Pipeline.pipeline в Applio для короткого звука (одним куском)."""
from pathlib import Path

import numpy as np

SR = 16000          # ContentVec и RMVPE работают на 16 кГц
WINDOW = 160        # 10 мс — шаг высоты голоса
T_PAD = 4800        # 0,3 с отражённого звука с каждой стороны (в Applio — секунда; короче — быстрее, на слух так же)
F0_MIN, F0_MAX = 50, 1100
KEEP = 5            # кадров (по 10 мс) отступа, которые всё же проходят через декодер


def _contentvec(path: Path):
    """HuBERT base из torchaudio с весами ContentVec (формат Hugging Face HubertModel)."""
    import json
    import torch
    from torchaudio.models import wav2vec2_model
    cfg = json.loads((path / "config.json").read_text(encoding="utf-8"))
    model = wav2vec2_model(
        extractor_mode=f"{cfg['feat_extract_norm']}_norm",
        extractor_conv_layer_config=list(zip(cfg["conv_dim"], cfg["conv_kernel"], cfg["conv_stride"])),
        extractor_conv_bias=cfg["conv_bias"], encoder_embed_dim=cfg["hidden_size"],
        encoder_projection_dropout=0.0, encoder_pos_conv_kernel=cfg["num_conv_pos_embeddings"],
        encoder_pos_conv_groups=cfg["num_conv_pos_embedding_groups"], encoder_num_layers=cfg["num_hidden_layers"],
        encoder_num_heads=cfg["num_attention_heads"], encoder_attention_dropout=0.0,
        encoder_ff_interm_features=cfg["intermediate_size"], encoder_ff_interm_dropout=0.0, encoder_dropout=0.0,
        encoder_layer_norm_first=cfg["do_stable_layer_norm"], encoder_layer_drop=0.0, aux_num_out=None)
    sd = torch.load(path / "pytorch_model.bin", map_location="cpu", weights_only=True)
    parts = {"feature_extractor.": model.feature_extractor, "feature_projection.": model.encoder.feature_projection,
             "encoder.": model.encoder.transformer}
    for prefix, module in parts.items():
        sub = {k[len(prefix):]: v for k, v in sd.items() if k.startswith(prefix)}
        pc = getattr(getattr(module, "pos_conv_embed", None), "conv", None)
        if pc is not None and hasattr(pc, "parametrizations"):       # новый weight_norm в torch: другие имена
            for a, b in (("pos_conv_embed.conv.weight_g", "pos_conv_embed.conv.parametrizations.weight.original0"),
                         ("pos_conv_embed.conv.weight_v", "pos_conv_embed.conv.parametrizations.weight.original1")):
                if a in sub:
                    sub[b] = sub.pop(a)
        module.load_state_dict(sub)
    return model.eval()


class Voice:
    """Один голос RVC: model — .pth из Applio, feats — признаки обучения одним .npy (extracted/*.npy из Applio подряд)."""

    def __init__(self, model: Path, feats: Path, base: Path, threads: int = 4):
        import torch
        torch.set_num_threads(threads)
        from rvc.algorithm.synthesizers import Synthesizer
        from rvc.rmvpe import RMVPE0Predictor
        cpt = torch.load(model, map_location="cpu", weights_only=False)
        cfg = list(cpt["config"])
        cfg[-3] = cpt["weight"]["emb_g.weight"].shape[0]
        self.sr = cfg[-1]
        self.f0 = bool(cpt.get("f0", 1))
        net = Synthesizer(*cfg, use_f0=self.f0, text_enc_hidden_dim=768 if cpt.get("version", "v1") == "v2" else 256,
                          vocoder=cpt.get("vocoder", "HiFi-GAN"))
        del net.enc_q
        net.load_state_dict(cpt["weight"], strict=False)
        self.net = net.float().eval()
        self.hubert = _contentvec(base / "embedders" / "contentvec")
        self.rmvpe = RMVPE0Predictor(str(base / "predictors" / "rmvpe.pt"), device="cpu")
        self.bank = torch.from_numpy(np.load(feats).astype(np.float32))      # признаки обучения: N × 768
        self.dec = self._onnx_dec(model, threads)

    def _onnx_dec(self, model: Path, threads: int):
        """Последний шаг (HiFi-GAN) — самый тяжёлый; в ONNX Runtime он в 1,6 раза быстрее, чем в torch.
        Файл .dec.onnx делается один раз рядом с моделью. Не вышло — остаётся torch."""
        if not self.f0:
            return None
        import torch
        path = model.with_suffix(".dec.onnx")
        try:
            if not path.exists() or path.stat().st_mtime < model.stat().st_mtime:
                ch = self.net.dec.conv_pre.in_channels
                gin = self.net.emb_g.embedding_dim
                tmp = path.with_suffix(".part")
                with torch.no_grad():
                    torch.onnx.export(self.net.dec, (torch.randn(1, ch, 100), torch.rand(1, 100) * 200 + 100,
                                                     torch.randn(1, gin, 1)), str(tmp), dynamo=False,
                                      input_names=["x", "f0", "g"], output_names=["y"], opset_version=17,
                                      dynamic_axes={"x": {2: "t"}, "f0": {1: "t"}, "y": {2: "n"}})
                tmp.replace(path)
            import onnxruntime as ort
            so = ort.SessionOptions()
            so.intra_op_num_threads = threads
            return ort.InferenceSession(str(path), so, providers=["CPUExecutionProvider"])
        except Exception:  # noqa: BLE001 — без ONNX просто медленнее
            return None

    def _pitch(self, x: np.ndarray, p_len: int, shift: float):
        x = x.astype(np.float32)
        scale = np.quantile(np.abs(x), 0.999)
        f0 = self.rmvpe.infer_from_audio(x / scale if scale > 0 else x, thred=0.03)[:p_len]
        f0 = f0 * 2 ** (shift / 12)
        mel_min, mel_max = 1127 * np.log(1 + F0_MIN / 700), 1127 * np.log(1 + F0_MAX / 700)
        m = 1127 * np.log(1 + f0 / 700)
        m[m > 0] = (m[m > 0] - mel_min) * 254 / (mel_max - mel_min) + 1
        m = np.clip(m, 1, 255)
        return np.rint(m).astype(np.int64), f0.astype(np.float32)

    def _retrieve(self, feats, rate: float):
        """Как index.search(k=8) в Applio: 8 ближайших признаков обучения, вес — 1/расстояние²."""
        import torch
        out = []
        for part in feats[0].split(512):
            d = torch.cdist(part, self.bank).pow(2)
            score, ix = d.topk(8, largest=False)
            w = 1 / score.clamp_min(1e-12).pow(2)
            w = w / w.sum(1, keepdim=True)
            out.append((self.bank[ix] * w.unsqueeze(-1)).sum(1))
        return torch.cat(out).unsqueeze(0) * rate + (1 - rate) * feats

    def convert(self, audio: np.ndarray, sr: int, shift: float = 0.0, index_rate: float = 0.5,
                protect: float = 0.33) -> np.ndarray:
        """Звук (моно, float32, любая частота) → тот же текст голосом модели, частота self.sr."""
        import torch
        import torch.nn.functional as F
        import torchaudio.functional as AF
        with torch.inference_mode():
            x = torch.from_numpy(np.asarray(audio, dtype=np.float32))
            if sr != SR:
                x = AF.resample(x, sr, SR)
            x = AF.highpass_biquad(AF.highpass_biquad(x, SR, 48.0), SR, 48.0)   # вместо фильтра Баттерворта 48 Гц
            a = x.numpy()
            a = np.pad(a, (T_PAD, T_PAD), mode="reflect")
            p_len = a.shape[0] // WINDOW
            feats = self.hubert(torch.from_numpy(a).float().view(1, -1))[0]
            feats0 = feats.clone()
            if index_rate > 0:
                feats = self._retrieve(feats, index_rate)
            feats = F.interpolate(feats.permute(0, 2, 1), scale_factor=2).permute(0, 2, 1)
            feats0 = F.interpolate(feats0.permute(0, 2, 1), scale_factor=2).permute(0, 2, 1)
            p_len = min(a.shape[0] // WINDOW, feats.shape[1])
            pitch = pitchf = None
            if self.f0:
                c, f = self._pitch(a, p_len, shift)
                pitch = torch.from_numpy(c[:p_len]).unsqueeze(0)
                pitchf = torch.from_numpy(f[:p_len]).unsqueeze(0)
                if protect < 0.5:                  # глухие звуки — ближе к исходным признакам
                    m = pitchf.clone()
                    m[pitchf > 0] = 1
                    m[pitchf < 1] = protect
                    feats = feats * m.unsqueeze(-1) + feats0 * (1 - m.unsqueeze(-1))
            args = (feats.float(), torch.tensor([p_len]), pitch, pitchf, torch.tensor([0]))
            z, nsff0, g = self.net.infer_latent(*args)[:3]
            # отступ нужен признакам и высоте голоса, а звуку — лишь 5 кадров по краям: декодер не тратит время зря
            cut = max(T_PAD // WINDOW - KEEP, 0)
            z = z[:, :, cut:z.shape[2] - cut]
            nsff0 = nsff0[:, cut:nsff0.shape[1] - cut] if nsff0 is not None else None
            if self.dec is not None:
                out = self.dec.run(None, {"x": z.numpy(), "f0": nsff0.float().numpy(), "g": g.numpy()})[0][0, 0]
            else:
                out = (self.net.dec(z, nsff0, g=g) if self.f0 else self.net.dec(z, g=g))[0, 0].numpy()
        pad = self.sr * min(KEEP, T_PAD // WINDOW) * WINDOW // SR
        out = out[pad:len(out) - pad]
        peak = np.abs(out).max() / 0.99
        return out / peak if peak > 1 else out
