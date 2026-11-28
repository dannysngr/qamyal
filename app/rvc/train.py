"""Обучение голоса RVC на речи одного человека — как train.py в Applio (лицензия MIT), но без librosa, scipy,
tensorboard и распределённого обучения: один процесс, одно устройство (CUDA, Apple MPS или процессор).

Запуск — отдельным процессом из Qamyal (voiceclone.train_rvc), папка work — его рабочая папка:
  python -X utf8 -m rvc.train prepare <work> <base>          куски речи clips/*.wav → data/*.npz и признаки.npy
  python -X utf8 -m rvc.train train <work> <base> <всего эпох> <эпох за запуск>
Обучение за один запуск идёт не дольше «эпох за запуск»: процесс копит память (на Mac 8 ГБ к ~8-й эпохе
не хватает), поэтому Qamyal перезапускает его, а он продолжает с последней сохранённой эпохи (G.pth, D.pth).
Ход — work/state.json; готовая модель — work/model.pth (формат Applio: её понимает и rvc.Voice)."""
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

SR = 40000                # частота модели (стартовые модели f0G40k/f0D40k)
SR16 = 16000              # ContentVec и RMVPE
PIECE, OVERLAP = 3.0, 0.3 # куски по 3 с с наложением 0,3 с — как «Automatic» в Applio
MIN_PIECE = 0.6           # короче — в обучение не берём (Applio отбрасывает < 50 кадров)
BATCH = 4
MAX_FRAMES = 900          # как в Applio: длиннее не берём
F0_MIN, F0_MAX = 50.0, 1100.0
CONFIG = {
    "train": {"seed": 1234, "learning_rate": 1e-4, "betas": [0.8, 0.99], "eps": 1e-9, "lr_decay": 0.999875,
              "segment_size": 12800, "c_mel": 45, "c_kl": 1.0},
    "data": {"sample_rate": SR, "filter_length": 2048, "hop_length": 400, "win_length": 2048,
             "n_mel_channels": 125, "mel_fmin": 0.0, "mel_fmax": None},
    "model": {"inter_channels": 192, "hidden_channels": 192, "filter_channels": 768, "text_enc_hidden_dim": 768,
              "n_heads": 2, "n_layers": 6, "kernel_size": 3, "p_dropout": 0, "resblock": "1",
              "resblock_kernel_sizes": [3, 7, 11], "resblock_dilation_sizes": [[1, 3, 5], [1, 3, 5], [1, 3, 5]],
              "upsample_rates": [10, 10, 2, 2], "upsample_initial_channel": 512,
              "upsample_kernel_sizes": [16, 16, 4, 4], "use_spectral_norm": False, "gin_channels": 256,
              "spk_embed_dim": 1},
}


def device():
    import torch
    if torch.cuda.is_available():
        return torch.device("cuda")
    if torch.backends.mps.is_available():
        return torch.device("mps")
    return torch.device("cpu")


class State:
    """work/state.json: что сейчас делается — его читает окно Qamyal."""

    def __init__(self, work: Path):
        self.path = work / "state.json"
        try:
            self.d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.d = {}

    def update(self, **kw):
        self.d.update(kw, at=time.time())
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)


# ---------- подготовка: куски, высота голоса, признаки ----------

def _pieces(x: np.ndarray) -> list:
    """Куски по 3 с с наложением; хвост короче 3 с — отдельным куском (как в Applio)."""
    n, step = int(PIECE * SR), int((PIECE - OVERLAP) * SR)
    out, start = [], 0
    while True:
        if len(x) - start > (PIECE + OVERLAP) * SR:
            out.append(x[start:start + n])
            start += step
        else:
            out.append(x[start:])
            return [p for p in out if len(p) >= MIN_PIECE * SR]


def _coarse(f0: np.ndarray) -> np.ndarray:
    mel_min, mel_max = 1127 * np.log(1 + F0_MIN / 700), 1127 * np.log(1 + F0_MAX / 700)
    m = 1127.0 * np.log(1.0 + f0 / 700.0)
    m = np.clip((m - mel_min) * 254 / (mel_max - mel_min) + 1, 1, 255)
    return np.rint(m).astype(np.int64)


def prepare(work: Path, base: Path) -> None:
    import soundfile as sf
    import torch
    import torchaudio.functional as AF
    from rvc import _contentvec
    from rvc.rmvpe import RMVPE0Predictor
    st = State(work)
    clips = sorted((work / "clips").glob("*.wav"))
    if not clips:
        raise RuntimeError("Нет кусков речи для обучения")
    data = work / "data"
    data.mkdir(exist_ok=True)
    for f in data.glob("*.npz"):
        f.unlink()
    st.update(stage="prepare", done=0, total=len(clips), error="")
    torch.set_num_threads(max(1, (os.cpu_count() or 2)))
    hubert = _contentvec(base / "embedders" / "contentvec")
    rmvpe = RMVPE0Predictor(str(base / "predictors" / "rmvpe.pt"), device="cpu")
    bank, k, voiced = [], 0, []
    with torch.inference_mode():
        for i, f in enumerate(clips):
            a, sr = sf.read(str(f), dtype="float32", always_2d=True)
            x = torch.from_numpy(a.mean(axis=1))
            x = AF.resample(x, sr, SR) if sr != SR else x
            x = AF.highpass_biquad(AF.highpass_biquad(x, SR, 48.0), SR, 48.0)    # вместо Баттерворта 48 Гц
            peak = float(x.abs().max())
            if peak > 0.99:
                x = x / peak * 0.99
            for p in _pieces(x.numpy()):
                p16 = AF.resample(torch.from_numpy(p), SR, SR16)
                feats = hubert(p16.view(1, -1))[0][0].numpy()                      # кадры по 20 мс × 768
                if np.isnan(feats).any():
                    continue
                f0 = rmvpe.infer_from_audio(p16.numpy(), thred=0.03).astype(np.float32)
                np.savez(data / f"{k:05d}.npz", wav=p.astype(np.float32), feats=feats.astype(np.float32),
                         pitch=_coarse(f0), pitchf=f0)
                bank.append(feats.astype(np.float32))
                voiced.append(f0[f0 > 0])
                k += 1
            st.update(done=i + 1)
    if k < BATCH * 3:
        raise RuntimeError("Слишком мало речи для обучения")
    np.save(work / "признаки.npy", np.concatenate(bank))
    # обычная высота голоса — по ней перевод подстраивает высоту голоса Piper к вашей
    (work / "голос.json").write_text(json.dumps({"f0": round(float(np.median(np.concatenate(voiced))), 1)}),
                                     encoding="utf-8")
    st.update(stage="prepared", pieces=k)


# ---------- данные для обучения ----------

def _spec(wav, n_fft, hop, win):
    """Амплитудная спектрограмма — как spectrogram_torch в Applio."""
    import torch
    import torch.nn.functional as F
    if wav.device.type == "mps":                       # комплексное БПФ на Metal не идёт — считаем на процессоре
        return _spec(wav.cpu(), n_fft, hop, win).to(wav.device)
    y = F.pad(wav.unsqueeze(1), ((n_fft - hop) // 2, (n_fft - hop) // 2), mode="reflect").squeeze(1)
    s = torch.stft(y, n_fft, hop_length=hop, win_length=win, window=torch.hann_window(win, device=y.device),
                   center=False, pad_mode="reflect", normalized=False, onesided=True, return_complex=True)
    return torch.sqrt(s.real.pow(2) + s.imag.pow(2) + 1e-6)


_MEL = {}


def _mel(wav):
    """Лог-мел-спектрограмма для потерь (банк фильтров — как librosa по умолчанию, через torchaudio)."""
    import torch
    from rvc.melbank import mel
    d = CONFIG["data"]
    spec = _spec(wav, d["filter_length"], d["hop_length"], d["win_length"])
    key = str(spec.device)
    if key not in _MEL:
        _MEL[key] = torch.from_numpy(mel(SR, d["filter_length"], d["n_mel_channels"], d["mel_fmin"],
                                         d["mel_fmax"])).to(spec.device)
    return torch.log(torch.matmul(_MEL[key], spec).clamp(min=1e-5))


class Pieces:
    """Куски из data/*.npz: (spec, wav, phone, pitch, pitchf) с выровненной длиной — как TextAudioLoaderMultiNSFsid."""

    def __init__(self, data: Path):
        self.files = sorted(data.glob("*.npz"))
        self.lengths = []
        for f in self.files:
            with np.load(f) as z:
                self.lengths.append(len(z["wav"]) // CONFIG["data"]["hop_length"])

    def __len__(self):
        return len(self.files)

    def __getitem__(self, i):
        import torch
        d = CONFIG["data"]
        with np.load(self.files[i]) as z:
            wav, phone, pitch, pitchf = z["wav"], z["feats"], z["pitch"], z["pitchf"]
        phone = np.repeat(phone, 2, axis=0)
        n = min(phone.shape[0], MAX_FRAMES)
        phone, pitch, pitchf = phone[:n], pitch[:n], pitchf[:n]
        wav = torch.from_numpy(wav).unsqueeze(0)
        spec = _spec(wav, d["filter_length"], d["hop_length"], d["win_length"])[0]
        m = min(len(phone), spec.shape[-1], len(pitch))
        return (spec[:, :m], wav[:, :m * d["hop_length"]], torch.from_numpy(phone[:m]),
                torch.from_numpy(pitch[:m]), torch.from_numpy(pitchf[:m]))


def _batches(ds: Pieces, epoch: int) -> list:
    """Похожие по длине куски — в одну пачку (меньше пустоты), порядок пачек — свой у каждой эпохи."""
    import torch
    g = torch.Generator().manual_seed(epoch)
    order = sorted(range(len(ds)), key=lambda i: ds.lengths[i])
    order = [i for i in order if ds.lengths[i] > 50]
    out = [order[k:k + BATCH] for k in range(0, len(order) - BATCH + 1, BATCH)]
    return [out[i] for i in torch.randperm(len(out), generator=g).tolist()]


def _collate(items):
    import torch
    items = sorted(items, key=lambda x: x[0].shape[1], reverse=True)
    b = len(items)
    ms, mw, mp = (max(x[k].shape[1 if k < 2 else 0] for x in items) for k in (0, 1, 2))
    spec = torch.zeros(b, items[0][0].shape[0], ms)
    wave = torch.zeros(b, 1, mw)
    phone = torch.zeros(b, mp, items[0][2].shape[1])
    pitch = torch.zeros(b, mp, dtype=torch.long)
    pitchf = torch.zeros(b, mp)
    sl, wl, pl = (torch.zeros(b, dtype=torch.long) for _ in range(3))
    for i, (s, w, ph, p, pf) in enumerate(items):
        spec[i, :, :s.shape[1]], sl[i] = s, s.shape[1]
        wave[i, :, :w.shape[1]], wl[i] = w, w.shape[1]
        phone[i, :ph.shape[0]], pl[i] = ph, ph.shape[0]
        pitch[i, :p.shape[0]], pitchf[i, :pf.shape[0]] = p, pf
    return phone, pl, pitch, pitchf, spec, sl, wave, wl, torch.zeros(b, dtype=torch.long)


# ---------- обучение ----------

def _save(path: Path, obj) -> None:
    import torch
    tmp = path.with_suffix(".part")
    torch.save(obj, tmp)
    os.replace(tmp, path)                 # не остаётся полузаписанного файла, если процесс прервут


def _old_names(sd: dict) -> dict:
    """Имена весов как у старого weight_norm (weight_g/weight_v): так модель понимают и Applio, и rvc.Voice."""
    return {k.replace(".parametrizations.weight.original0", ".weight_g")
             .replace(".parametrizations.weight.original1", ".weight_v"): v for k, v in sd.items()}


def export(net_g, path: Path, epoch: int, step: int) -> None:
    """Модель для перекраски — как extract_model в Applio (веса float16, без enc_q)."""
    from collections import OrderedDict
    d, m = CONFIG["data"], CONFIG["model"]
    sd = _old_names({k: v.half().cpu() for k, v in net_g.state_dict().items() if "enc_q" not in k})
    cpt = OrderedDict(weight=sd)
    cpt["config"] = [d["filter_length"] // 2 + 1, 32, m["inter_channels"], m["hidden_channels"], m["filter_channels"],
                     m["n_heads"], m["n_layers"], m["kernel_size"], m["p_dropout"], m["resblock"],
                     m["resblock_kernel_sizes"], m["resblock_dilation_sizes"], m["upsample_rates"],
                     m["upsample_initial_channel"], m["upsample_kernel_sizes"], m["spk_embed_dim"],
                     m["gin_channels"], SR]
    cpt.update(epoch=epoch, step=step, sr=SR, f0=True, version="v2", vocoder="HiFi-GAN",
               embedder_model="contentvec", speakers_id=1, model_name="my-voice")
    _save(path, cpt)


def train(work: Path, base: Path, total: int, chunk: int) -> None:
    import torch
    from rvc.algorithm import commons
    from rvc.algorithm.discriminators import MultiPeriodDiscriminator
    from rvc.algorithm.synthesizers import Synthesizer
    from rvc.losses import discriminator_loss, feature_loss, generator_loss, kl_loss
    st = State(work)
    tr, d, m = CONFIG["train"], CONFIG["data"], CONFIG["model"]
    dev = device()
    torch.manual_seed(tr["seed"])
    if dev.type == "cpu":
        torch.set_num_threads(max(1, (os.cpu_count() or 2)))
    ds = Pieces(work / "data")
    if len(_batches(ds, 0)) < 3:
        raise RuntimeError("Слишком мало речи для обучения")
    net_g = Synthesizer(d["filter_length"] // 2 + 1, tr["segment_size"] // d["hop_length"],
                        **{k: v for k, v in m.items() if k != "use_spectral_norm"},
                        use_f0=True, sr=SR, vocoder="HiFi-GAN", checkpointing=dev.type != "cuda",
                        randomized=True).to(dev)
    net_d = MultiPeriodDiscriminator(m["use_spectral_norm"], checkpointing=dev.type != "cuda", version="v2").to(dev)
    opt_g = torch.optim.AdamW(net_g.parameters(), tr["learning_rate"], betas=tr["betas"], eps=tr["eps"])
    opt_d = torch.optim.AdamW(net_d.parameters(), tr["learning_rate"], betas=tr["betas"], eps=tr["eps"])
    gp, dp = work / "G.pth", work / "D.pth"
    if gp.exists() and dp.exists():                              # продолжаем с сохранённой эпохи
        cg = torch.load(gp, map_location="cpu", weights_only=True)
        cd = torch.load(dp, map_location="cpu", weights_only=True)
        net_g.load_state_dict(cg["model"])
        net_d.load_state_dict(cd["model"])
        opt_g.load_state_dict(cg["optimizer"])
        opt_d.load_state_dict(cd["optimizer"])
        start = cg["epoch"] + 1
        del cg, cd
    else:                                                        # первый запуск — от стартовых моделей
        pg = torch.load(base / "pretraineds" / "f0G40k.pth", map_location="cpu", weights_only=True)["model"]
        pg["emb_g.weight"] = net_g.emb_g.weight.detach().clone().cpu()   # свой голос — один, не 109 из основы
        net_g.load_state_dict(pg)
        net_d.load_state_dict(torch.load(base / "pretraineds" / "f0D40k.pth", map_location="cpu",
                                         weights_only=True)["model"])
        start = 1
        del pg
    sch_g = torch.optim.lr_scheduler.ExponentialLR(opt_g, gamma=tr["lr_decay"], last_epoch=start - 2)
    sch_d = torch.optim.lr_scheduler.ExponentialLR(opt_d, gamma=tr["lr_decay"], last_epoch=start - 2)
    if start > total:
        st.update(stage="done", epoch=total, epochs=total)
        return
    per_epoch = len(_batches(ds, 0))
    step = (start - 1) * per_epoch
    for epoch in range(start, min(total, start + chunk - 1) + 1):
        t0 = time.time()
        batches = _batches(ds, epoch)
        st.update(stage="train", epoch=epoch, epochs=total, batch=0, batches=len(batches), device=dev.type, error="")
        net_g.train()
        net_d.train()
        for b, idx in enumerate(batches):
            phone, pl, pitch, pitchf, spec, sl, wave, wl, sid = (t.to(dev) for t in _collate([ds[i] for i in idx]))
            y_hat, ids_slice, x_mask, z_mask, (z, z_p, m_p, logs_p, m_q, logs_q) = net_g(
                phone, pl, pitch, pitchf, spec, sl, sid)
            wave = commons.slice_segments(wave, ids_slice * d["hop_length"], tr["segment_size"], dim=3)
            y_d_r, y_d_g, _, _ = net_d(wave, y_hat.detach())
            loss_d, _, _ = discriminator_loss(y_d_r, y_d_g)
            opt_d.zero_grad()
            loss_d.backward()
            opt_d.step()
            net_d.requires_grad_(False)
            _, y_d_g, fmap_r, fmap_g = net_d(wave, y_hat)
            loss_mel = torch.nn.functional.l1_loss(_mel(wave.float().squeeze(1)), _mel(y_hat.float().squeeze(1)))
            loss = (generator_loss(y_d_g)[0] + feature_loss(fmap_r, fmap_g) + loss_mel * tr["c_mel"]
                    + kl_loss(z_p, logs_q, m_p, logs_p, z_mask) * tr["c_kl"])
            opt_g.zero_grad()
            loss.backward()
            opt_g.step()
            net_d.requires_grad_(True)
            step += 1
            if b % 5 == 0 or b == len(batches) - 1:
                st.update(batch=b + 1, loss=round(float(loss.detach()), 2))
        sch_g.step()
        sch_d.step()
        _save(gp, {"model": net_g.state_dict(), "optimizer": opt_g.state_dict(), "epoch": epoch})
        _save(dp, {"model": net_d.state_dict(), "optimizer": opt_d.state_dict(), "epoch": epoch})
        st.update(sec_epoch=round(time.time() - t0, 1), saved=epoch)
        if epoch >= total:
            export(net_g, work / "model.pth", epoch, step)
            st.update(stage="done")
            return


def main(argv):
    cmd, work, base = argv[0], Path(argv[1]), Path(argv[2])
    try:
        if cmd == "prepare":
            prepare(work, base)
        else:
            train(work, base, int(argv[3]), int(argv[4]))
    except Exception as e:  # noqa: BLE001 — причина — в окно
        State(work).update(error=f"{e.__class__.__name__}: {e}"[:300])
        raise


if __name__ == "__main__":
    if sys.platform == "darwin":
        os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    main(sys.argv[1:])
