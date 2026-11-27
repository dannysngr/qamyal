"""Замена librosa.filters.mel для RMVPE: тот же банк фильтров (HTK-шкала, нормировка Slaney) через torchaudio."""
import numpy as np


def mel(sr, n_fft, n_mels=128, fmin=0.0, fmax=None, htk=False):
    import torchaudio.functional as AF
    fb = AF.melscale_fbanks(n_fft // 2 + 1, float(fmin), float(fmax or sr / 2), n_mels, sr,
                            norm="slaney", mel_scale="htk" if htk else "slaney")
    return fb.T.numpy().astype(np.float32)
