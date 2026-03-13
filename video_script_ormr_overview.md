# ORMR Overview — 1 Minute Video Script

**Estimated read time: ~60–75 seconds at natural pace**

---

## SCRIPT

So what is ORMR?

ORMR — named after the Old Norse word for serpent — is an automated trading bot that captures yield from interest rate swaps on the Boros protocol.

**What's Boros?** Boros is Pendle Finance's on-chain interest rate derivatives platform running on Arbitrum. It offers what are called Yield Units — or YUs — which let you swap a fixed APR for a floating funding rate. Think of it like betting on whether funding rates will go up or down for assets like BTC, ETH, SOL, even gold.

ORMR's job is to find the moments when the gap between the fixed rate and the floating rate creates a profitable carry opportunity — and then execute that trade automatically.

**So where does Synth come in?** Synth is the intelligence layer. We pull three data streams from the Synth API:

One — **volatility forecasts**, which predict whether vol is expanding or contracting over the next 24 hours. Expanding vol means funding rate spikes are likely ahead.

Two — **price predictions**, which give us a directional bias. If the price prediction contradicts the trade direction, we block the entry entirely.

Three — **liquidation cascade probabilities**, which flag when forced liquidations could cause sudden funding rate dislocations.

These three signals feed into a four-case decision engine: if vol is expanding, we go long on rates. If contracting, we short. If a liquidation cascade is likely, we trade the spike. And if vol is stable, we just harvest the carry.

From there, the signal passes through a risk manager, then executes on-chain through the Boros SDK.

That's ORMR in a nutshell — Synth provides the intelligence, ORMR makes the decisions, and Boros executes the trades.

---

## TIMING NOTES

- At a comfortable speaking pace (~150 words/min), this script runs approximately **65–75 seconds**
- To tighten to 60 seconds: speed up slightly or trim the liquidation cascade bullet
- Total word count: ~230 words
