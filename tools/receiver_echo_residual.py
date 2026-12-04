"""Causal, offline echo projection for an experimental near-end VAD input."""
import numpy as np

from tools.receiver_candidate_panel import LocalSpeechProbability


def decimate(samples, kernel):
    filtered = np.convolve(samples.astype(np.float32) / 32768, kernel, mode="full")[:len(samples)]
    return filtered[2::3].astype(np.float32)


def coarse(samples):
    count = len(samples) // 4 * 4
    low = samples[:count].reshape(-1, 4).mean(axis=1)
    return low - .75 * np.r_[0., low[:-1]]


class EchoResidualSpeech(LocalSpeechProbability):
    """Fit short echo paths on preceding samples and validate prediction on each subsequent block."""
    block = 512        # 32 ms at 16 kHz
    history = 2048     # 128 ms for delay estimation and regression
    delay_limit = 3200 # up to 200 ms of possible speaker delay

    def __init__(self, far48):
        super().__init__()
        far = decimate(far48, self.kernel)
        self.padding = self.delay_limit + self.history + 64
        self.far = np.pad(far, (self.padding, 16000 * 12))
        self.far4 = coarse(self.far)
        self.details = {}

    def delay(self, signal, start, exclude=None):
        y = coarse(signal)
        lag4 = self.delay_limit // 4
        at = (self.padding + start) // 4
        ref = self.far4[at - lag4:at + len(y)]
        power = np.r_[0., np.cumsum(ref * ref, dtype=np.float64)]
        energy = power[len(y):] - power[:-len(y)]
        score = np.abs(np.correlate(ref, y, "valid")) / np.sqrt(np.maximum(energy * np.dot(y, y), 1e-14))
        if exclude is not None:
            block = lag4 - exclude // 4
            score[max(0, block - 24):block + 25] = 0
        best = int(score.argmax())
        return 4 * (lag4 - best) if score[best] >= .32 else None

    def columns(self, start, count, taps, stride=1):
        at = self.padding + start
        return np.column_stack([self.far[at - lag:at - lag + count:stride] for lag in taps])

    def fit(self, start, previous):
        primary = self.delay(previous, start)
        if primary is None:
            return None

        def tapset(lag):
            return [lag + k for k in (-5, -3, -2, -1, 0, 1, 2, 3, 5, 8, 13, 21, 34, 55)
                    if 0 <= lag + k <= self.delay_limit]

        def solve(taps):
            x = self.columns(start, self.history, taps, stride=4)
            cov = x.T @ x
            ridge = .003 * float(np.trace(cov)) / len(taps) + 1e-7
            cov.flat[::len(taps) + 1] += ridge
            return np.linalg.solve(cov, x.T @ previous[::4])

        taps = tapset(primary)
        coeff = solve(taps)
        residual = previous - self.columns(start, self.history, taps) @ coeff
        secondary = self.delay(residual, start, exclude=primary)
        if secondary is not None:
            taps = sorted(set(taps + tapset(secondary)))
            coeff = solve(taps)
        return taps, coeff

    def scores(self, near48, digest):
        if digest in self.cache:
            return self.cache[digest]
        near = decimate(near48, self.kernel)
        self.model.reset_states()
        scores = []
        model = None
        reduced = 0
        original_power = remaining_power = 0.
        for end in range(self.block, len(near) + 1, self.block):
            start = end - self.block
            y = near[start:end]
            energy = float(y @ y)
            if start >= self.history and (start // self.block) % 3 == 0:
                previous = near[start - self.history:start]
                if np.mean(previous * previous) >= .004 ** 2:
                    updated = self.fit(start - self.history, previous)
                    if updated is not None:
                        model = updated
            residual = y
            if model is not None and energy > 1e-8:
                taps, coefficients = model
                predicted = self.columns(start, self.block, taps) @ coefficients
                candidate = y - predicted
                if float(candidate @ candidate) <= .9 * energy:
                    residual = candidate
                    reduced += 1
            original_power += energy
            remaining_power += float(residual @ residual)
            scores.append(float(self.model(residual.astype(np.float32), 16000)[0, 0]))
        self.cache[digest] = np.asarray(scores, dtype="<f4")
        self.details[digest] = {"frames": len(scores), "echo_reduced_frames": reduced,
                                "residual_energy_fraction": round(remaining_power / original_power, 6) if original_power else None}
        return self.cache[digest]
