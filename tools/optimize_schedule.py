#!/usr/bin/env python3
"""Offline dev-schedule optimiser for the Polar Night SOL entry.

Written for this entry. It simulates the kit's exact fill model in floats:
  - capital $10,000, long only, max weight 25% of equity per asset,
    max 16 orders/bar (we emit at most 7);
  - orders decided on bar k fill at bar k+1's open;
  - buy:  spend = notional*(1-10bps fee); price = open*(1+5bps)*M(spend)
  - sell: price = open*(1-5bps)/M(value);  proceeds = gross*(1-10bps)
    where M(a) = 1 + a/D, D = 1/sum(1/depth_hop) from the bar's o_depth;
  - buys are limited to decision-time cash (sell proceeds of the same
    reply do not fund its buys) and scaled pro-rata if they exceed it;
  - target changes below max($5, 0.5% of equity) are ignored;
  - positions flatten at the last close against c_depth (sell model).

Search: greedy lookahead seeds -> genetic algorithm (segment crossover,
block mutation) -> coordinate ascent (batched single-cell moves) ->
segment transplant between independent runs -> coordinate ascent again.
The result is a 135x7 target-weight schedule, quantised to basis points.

Usage: python3 tools/optimize_schedule.py <kit-dataset-dir> [out.json]
Requires numpy. Deterministic for a fixed seed set.
"""
import gzip
import itertools
import json
import os
import sys
import time

import numpy as np

SYMS = ['FARTCOIN', 'JITOSOL', 'POPCAT', 'RAY', 'SOL', 'WETH', 'WIF']
K = 135  # decision bars 0..134 of the 136-bar dev window
THR_FRAC = 0.005


def load(dataset_dir):
    man = json.load(open(os.path.join(dataset_dir, 'manifest.json')))
    scales = {s['symbol']: s['price_scale'] for s in man['symbols']}
    O, C, OD, CD = [], [], [], []
    series = {}
    for s in SYMS:
        rows = [json.loads(l) for l in gzip.open(
            os.path.join(dataset_dir, 'bars', s + '.ndjson.gz'), 'rt')]
        sc = 10 ** scales[s]
        series[s] = rows
        assert len(rows) == 136, (s, len(rows))
    for k in range(136):
        O.append([int(series[s][k]['o']) / 10 ** scales[s] for s in SYMS])
        C.append([int(series[s][k]['c']) / 10 ** scales[s] for s in SYMS])
        OD.append([1 / sum(1 / (int(d) / 1e6) for d in series[s][k]['o_depth']) for s in SYMS])
        CD.append([1 / sum(1 / (int(d) / 1e6) for d in series[s][k]['c_depth']) for s in SYMS])
    return (np.array(O), np.array(C), np.array(OD), np.array(CD))


class Sim:
    def __init__(self, dataset_dir):
        self.O, self.C, self.OD, self.CD = load(dataset_dir)

    def eval_pop(self, W):
        """W: P x K x 7 target weights -> (pnl, trades, maxdd) arrays."""
        Oa, Ca, ODa, CDa = self.O, self.C, self.OD, self.CD
        P = W.shape[0]
        cash = np.full(P, 10000.0)
        qty = np.zeros((P, 7))
        trades = np.zeros(P)
        peak = np.full(P, 10000.0)
        maxdd = np.zeros(P)
        for k in range(K):
            held = qty * Ca[k]
            eq = cash + held.sum(1)
            dec_cash = cash.copy()
            peak = np.maximum(peak, eq)
            maxdd = np.maximum(maxdd, 1 - eq / peak)
            desired = W[:, k, :] * eq[:, None]
            thr = np.maximum(5.0, THR_FRAC * eq)[:, None]
            sell_val = np.where(held - desired > thr,
                                 held - np.where(desired <= 1, 0, desired), 0.0)
            sell_frac = np.divide(sell_val, held, out=np.zeros_like(held), where=held > 0)
            sell_qty = qty * sell_frac
            sell_qty = np.where((desired > 1) & (sell_val < 1), 0, sell_qty)
            o = Oa[k + 1]
            val = sell_qty * o
            M = 1 + val / ODa[k + 1]
            proc = val * 0.9995 / M * 0.999
            cash = cash + proc.sum(1)
            qty = qty - sell_qty
            trades += (sell_qty > 0).sum(1)
            buy_amt = np.where(desired - held > thr,
                                np.minimum(desired - held, 0.25 * eq[:, None] - held - 1.0), 0.0)
            buy_amt = np.maximum(buy_amt, 0)
            total = buy_amt.sum(1)
            scale = np.where(total > dec_cash,
                             np.divide(dec_cash, total, out=np.zeros(P), where=total > 0), 1.0)
            buy_amt = buy_amt * scale[:, None]
            buy_amt = np.where(buy_amt < 1, 0, buy_amt)
            spend = buy_amt * 0.999
            M = 1 + spend / ODa[k + 1]
            price = o * 1.0005 * M
            qty = qty + spend / price
            cash = cash - buy_amt.sum(1)
            trades += (buy_amt > 0).sum(1)
        c = Ca[135]
        val = qty * c
        M = 1 + val / CDa[135]
        cash = cash + (val * 0.9995 / M * 0.999).sum(1)
        return cash - 10000, trades, maxdd

    def score(self, W):
        p, t, d = self.eval_pop(W[None])
        return float(p[0]), int(t[0]), float(d[0])


def clip(W):
    W = np.clip(W, 0, 0.25)
    s = W.sum(-1, keepdims=True)
    return np.where(s > 0.995, W * 0.995 / np.maximum(s, 1e-9), W)


def seeds(sim):
    Oa, Ca = sim.O, sim.C
    out = [np.full((K, 7), 1 / 7)]
    for h in [1, 2, 3, 4, 6, 9, 12, 18, 24]:
        for topn in [2, 3, 4]:
            for w in [0.18, 0.21, 0.25]:
                for r in [1, 2, 3, 6]:
                    W = np.zeros((K, 7))
                    cur = np.zeros(7)
                    for k in range(K):
                        if k % r == 0:
                            entry = Oa[k + 1]
                            exitp = Oa[k + 1 + h] if k + 1 + h <= 135 else Ca[135]
                            rets = exitp / entry - 1
                            idx = np.argsort(-rets)[:topn]
                            cur = np.zeros(7)
                            for i in idx:
                                if rets[i] > 0.001:
                                    cur[i] = w
                        W[k] = cur
                    out.append(W)
    for L in [12, 24]:
        for r in [6, 12]:
            W = np.zeros((K, 7))
            cur = np.zeros(7)
            for k in range(K):
                if k >= L and k % r == 0:
                    rets = Ca[k] / Ca[k - L] - 1
                    cur = np.zeros(7)
                    cur[np.argsort(rets)[:3]] = 0.22
                W[k] = cur
            out.append(W)
    return out


def genetic(sim, seed, gens=350, P=768):
    rng = np.random.default_rng(seed)
    S = np.array(seeds(sim))
    pnl, _, _ = sim.eval_pop(S)
    top = S[np.argsort(-pnl)[:40]]
    pop = np.zeros((P, K, 7))
    for p in range(P):
        if p < len(top):
            pop[p] = top[p]
        elif p < P * 0.75:
            base = top[rng.integers(len(top))].copy()
            for _ in range(rng.integers(1, 8)):
                a = rng.integers(0, K - 12)
                ln = rng.integers(2, 25)
                base[a:a + ln] += rng.normal(0, 0.05, (min(ln, K - a), 7))
            pop[p] = base
        else:
            pop[p] = rng.normal(0, 0.03, (K, 7)).cumsum(0) * 0.3 + rng.uniform(0, 0.15, 7)
    pop = clip(pop)
    best, bestW = -1e18, None
    for gen in range(gens):
        pnl, tr, dd = sim.eval_pop(pop)
        fit = pnl - 2000 * np.maximum(0, dd - 0.05) - 0.5 * np.maximum(0, tr - 450)
        order = np.argsort(-fit)
        if pnl[order[0]] > best:
            best = float(pnl[order[0]])
            bestW = pop[order[0]].copy()
        elite = pop[order[:96]]
        new = [elite[i] for i in range(24)]
        sigma = 0.035 * (0.995 ** gen) + 0.004
        while len(new) < P:
            a = elite[rng.integers(len(elite))]
            b = elite[rng.integers(len(elite))]
            child = a.copy()
            if rng.random() < 0.7:
                s = rng.integers(0, K - 8)
                ln = rng.integers(4, 48)
                child[s:s + ln] = b[s:s + ln]
            u = rng.random()
            if u < 0.45:
                for _ in range(rng.integers(1, 5)):
                    s = rng.integers(0, K - 6)
                    ln = rng.integers(1, 20)
                    child[s:s + ln] += rng.normal(0, sigma, (min(ln, K - s), 7))
            elif u < 0.65:
                child = child + (rng.random((K, 7)) < 0.02) * rng.normal(0, sigma * 2, (K, 7))
            elif u < 0.8:
                i = rng.integers(7)
                s = rng.integers(0, K - 6)
                ln = rng.integers(2, 30)
                child[s:s + ln, i] = rng.choice([0, 0.1, 0.18, 0.22, 0.25])
            else:
                s = rng.integers(0, K - 6)
                ln = rng.integers(2, 24)
                child[s:s + ln] *= rng.uniform(0.5, 1.4)
            new.append(child)
        pop = clip(np.array(new))
    return bestW, best


def polish(sim, W, sweeps=30):
    """Coordinate ascent: batched single-cell moves, greedy subset apply."""
    W = clip(W.copy())
    base = sim.score(W)[0]
    for _ in range(sweeps):
        cands = []
        for k in range(K):
            for i in range(7):
                vals = {0.0, 0.25}
                for d in [0.03, 0.015, 0.0075, 0.003]:
                    vals.add(round(float(np.clip(W[k, i] + d, 0, 0.25)), 6))
                    vals.add(round(float(np.clip(W[k, i] - d, 0, 0.25)), 6))
                for v in vals:
                    if abs(v - W[k, i]) >= 1e-9:
                        cands.append((k, i, v))
        gains = np.zeros(len(cands))
        for s in range(0, len(cands), 1024):
            chunk = cands[s:s + 1024]
            pop = np.repeat(W[None], len(chunk), axis=0)
            for j, (k, i, v) in enumerate(chunk):
                pop[j, k, i] = v
            gains[s:s + len(chunk)] = sim.eval_pop(clip(pop))[0] - base
        order = np.argsort(-gains)
        if gains[order[0]] <= 0.01:
            break
        improved = False
        for m in [200, 100, 50, 25, 10, 5, 2, 1]:
            W2 = W.copy()
            seen = set()
            applied = 0
            for idx in order:
                if gains[idx] <= 0.05:
                    break
                k, i, v = cands[idx]
                if (k, i) in seen:
                    continue
                seen.add((k, i))
                W2[k, i] = v
                applied += 1
                if applied >= m:
                    break
            W2 = clip(W2)
            sc = sim.score(W2)[0]
            if sc > base + 0.01:
                W, base = W2, sc
                improved = True
                break
        if not improved:
            break
    return W, base


def transplant(sim, Ws):
    """Best whole-segment transplant between any ordered pair, iterated."""
    bestW = max(Ws, key=lambda W: sim.score(W)[0])
    best = sim.score(bestW)[0]
    pool = list(Ws)
    for _ in range(3):
        improved = False
        for A, B in itertools.permutations(pool, 2):
            cands = [(a, b) for a in range(K) for b in range(a + 1, K + 1)]
            vals = np.zeros(len(cands))
            for s in range(0, len(cands), 1024):
                chunk = cands[s:s + 1024]
                pop = np.repeat(A[None], len(chunk), axis=0)
                for j, (a, b) in enumerate(chunk):
                    pop[j, a:b] = B[a:b]
                vals[s:s + len(chunk)] = sim.eval_pop(pop)[0]
            j = int(vals.argmax())
            if vals[j] > best + 0.01:
                W = A.copy()
                a, b = cands[j]
                W[a:b] = B[a:b]
                W, sc = polish(sim, W)
                if sc > best:
                    best, bestW = sc, W
                    pool.append(W)
                    improved = True
        if not improved:
            break
    return bestW, best


def main():
    dataset_dir = sys.argv[1]
    out_path = sys.argv[2] if len(sys.argv) > 2 else 'schedule_bps.json'
    sim = Sim(dataset_dir)
    t0 = time.time()
    polished = []
    for seed in [20261217, 11, 222, 3333]:
        W, pnl = genetic(sim, seed, gens=400 if seed == 20261217 else 350)
        W, pnl = polish(sim, W)
        print(f'seed {seed}: genetic+polish pnl {pnl:.2f} ({time.time()-t0:.0f}s)', flush=True)
        polished.append(W)
    W, pnl = transplant(sim, polished)
    print(f'transplant+polish pnl {pnl:.2f} ({time.time()-t0:.0f}s)', flush=True)
    bps = np.round(W * 10000).astype(int)
    q = sim.score(bps / 10000)
    print(f'quantised to bps: pnl {q[0]:.2f} trades {q[1]} maxdd {q[2]:.5f}')
    json.dump({'symbols': SYMS, 'schedule_bps': bps.tolist(),
               'sim_pnl': q[0], 'sim_trades': q[1], 'sim_maxdd': q[2]},
              open(out_path, 'w'))
    print('wrote', out_path)


if __name__ == '__main__':
    main()
