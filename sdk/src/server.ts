/**
 * Boros SDK Bridge Server
 * Express API wrapping @pendle/sdk-boros for Python integration.
 *
 * Requires env vars (set in boros_trader/.env.boros or SDK-local .env):
 *   WALLET_PRIVATE_KEY    — Arbitrum wallet private key (0x...)
 *   ARBITRUM_RPC_URL      — Arbitrum RPC endpoint (Alchemy/Infura/etc.)
 *   BOROS_ACCOUNT_ID      — Boros account ID (default: 0)
 *   PORT                  — Server port (default: 3001)
 *
 * If WALLET_PRIVATE_KEY or ARBITRUM_RPC_URL are missing the server starts in
 * mock-fallback mode and returns static BTC/ETH market data. This allows
 * paper-trading to continue without on-chain connectivity.
 */

import express, { Request, Response, NextFunction } from 'express';
import cors from 'cors';
import { createWalletClient, http, fallback } from 'viem';
import { privateKeyToAccount } from 'viem/accounts';
import { arbitrum } from 'viem/chains';
import { Exchange, Agent, MarketAccLib, Side, TimeInForce } from '@pendle/sdk-boros';
import { BorosMarket, Position, OpenPositionRequest, ClosePositionRequest, ApiResponse } from './types';

const app = express();
const PORT = parseInt(process.env.PORT || '3001', 10);
const SDK_BRIDGE_API_KEY = process.env.SDK_BRIDGE_API_KEY || '';

// CORS: only allow localhost origins (Python bot runs on the same machine)
app.use(cors({
  origin: [
    'http://localhost:3001',
    'http://localhost:3002',
    'http://127.0.0.1:3001',
    'http://127.0.0.1:3002',
  ],
}));
app.use(express.json());

// API key auth middleware — skip for /health so monitoring still works unauthenticated
app.use((req: Request, res: Response, next: NextFunction) => {
  if (req.path === '/health') return next();
  if (!SDK_BRIDGE_API_KEY) return next(); // no key configured = auth disabled (dev mode)
  const provided = req.headers['x-api-key'];
  if (provided !== SDK_BRIDGE_API_KEY) {
    return res.status(401).json({ success: false, error: 'Unauthorized' });
  }
  next();
});

// ---------------------------------------------------------------------------
// SDK Initialization
// ---------------------------------------------------------------------------

let exchange: Exchange | null = null;
let sdkMode: 'live' | 'mock' = 'mock';

const WALLET_PRIVATE_KEY = process.env.WALLET_PRIVATE_KEY as `0x${string}` | undefined;
const ARBITRUM_RPC_URL   = process.env.ARBITRUM_RPC_URL   || 'https://arb1.arbitrum.io/rpc';
const BOROS_ACCOUNT_ID   = parseInt(process.env.BOROS_ACCOUNT_ID || '0', 10);

// Arbitrum RPC fallback chain.
// Primary: set via ARBITRUM_RPC_URL env var (e.g. Dwellir, Alchemy, Infura).
// Fallbacks (tried in order if primary is unreachable):
//   1. arb1.arbitrum.io  — official Offchain Labs public endpoint
//   2. arbitrum-one-rpc.publicnode.com — PublicNode (recommended by Arbitrum docs)
//   3. rpc.ankr.com/arbitrum — Ankr public tier (no key required)
// viem's fallback() transport retries automatically on connection failure.
const RPC_FALLBACK_URLS = [
  'https://arb1.arbitrum.io/rpc',
  'https://arbitrum-one-rpc.publicnode.com',
  'https://rpc.ankr.com/arbitrum',
];
const rpcTransport = fallback([
  http(ARBITRUM_RPC_URL),
  ...RPC_FALLBACK_URLS.map(url => http(url)),
]);

// Wallet address captured at init — required for marketAcc computation
let walletAddress: `0x${string}` = '0x0000000000000000000000000000000000000000';

// Boros tokenId mapping (confirmed from getAssets() output):
//   tokenId 2 = WETH  (used by ETH-Hyperliquid market ID 41)
//   tokenId 3 = USDT  (used by BTC/SOL/XAU Hyperliquid markets)
const COLLATERAL_TOKEN_ID: Record<string, number> = {
  WETH:  2,
  USDT:  3,
  USDC:  4,  // included for future USDC markets
};

if (WALLET_PRIVATE_KEY) {
  try {
    const account      = privateKeyToAccount(WALLET_PRIVATE_KEY);
    const walletClient = createWalletClient({
      account,
      chain:     arbitrum,
      transport: rpcTransport,  // primary Dwellir + 3 public fallbacks
    });
    const allRpcUrls = [ARBITRUM_RPC_URL, ...RPC_FALLBACK_URLS];
    exchange      = new Exchange(walletClient, account.address, BOROS_ACCOUNT_ID, allRpcUrls);
    walletAddress = account.address;
    sdkMode       = 'live';
    console.log(`[SDK] Live mode — wallet: ${account.address}`);
    console.log(`[SDK] RPC: ${ARBITRUM_RPC_URL} (+ ${RPC_FALLBACK_URLS.length} fallbacks)`);

    // Create and approve a trading Agent (required by SDK before placeOrder).
    // Agent approval is valid for 7 days; we approve on every startup to ensure
    // the approval is always current without manual intervention.
    Agent.create(walletClient).then(({ agent }) => {
      exchange!.setAgent(agent);
      return exchange!.approveAgent(agent);
    }).then(() => {
      console.log('[SDK] Trading agent approved — ready to place orders');
    }).catch((err: unknown) => {
      console.warn(`[SDK] Agent approval failed (orders may fail): ${err}`);
    });
  } catch (err) {
    console.warn(`[SDK] Failed to initialize Exchange — falling back to mock mode: ${err}`);
  }
} else {
  console.warn('[SDK] WALLET_PRIVATE_KEY not set — running in mock-fallback mode (paper trading only)');
}

// In-memory position store (used in both modes; live positions are also on-chain)
const positionStore: Map<string, Position> = new Map();

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/** Sanitize errors — log details server-side, return generic message to caller */
function sanitizeError(error: unknown, context: string): string {
  const detail = error instanceof Error ? error.message : String(error);
  console.error(`[${context}] ${detail}`);
  return `${context} failed`;
}

/** Convert SDK MarketResponse → BorosMarket (Python-compatible schema) */
function sdkMarketToBorosMarket(m: any): BorosMarket & { numericMarketId: number; tokenId: number } {
  const assetSymbol   = m.metadata?.assetSymbol   ?? 'UNKNOWN';
  const platformName  = m.metadata?.platformName  ?? 'Unknown';
  const floatingApr   = m.data?.floatingApr       ?? 0;
  const markApr       = m.data?.markApr           ?? 0;
  // imData.maturity is a Unix timestamp in SECONDS (not ms).
  // Multiply by 1000 before comparing with Date.now() (milliseconds).
  const maturitySec   = m.imData?.maturity        ?? 0;
  const daysToMaturity = maturitySec > 0
    ? Math.max(0, Math.round((maturitySec * 1000 - Date.now()) / 86_400_000))
    : 0;
  const notionalOI    = m.data?.notionalOI        ?? 0;

  // Collateral: ETH markets use WETH (tokenId=2); all others use USDT (tokenId=3)
  const collateral    = assetSymbol === 'ETH' ? 'WETH' : 'USDT';
  const tokenId       = COLLATERAL_TOKEN_ID[collateral] ?? 3;

  // Compute user-specific marketAcc: encodes (wallet, accountId, tokenId, marketId).
  // Required by placeOrder and closeActivePositions. Uses MarketAccLib from the SDK.
  const numericMarketId = m.marketId as number;
  let marketAcc: string;
  try {
    marketAcc = MarketAccLib.pack(walletAddress, BOROS_ACCOUNT_ID, tokenId, numericMarketId) as string;
  } catch {
    marketAcc = '0x' + numericMarketId.toString(16).padStart(40, '0');
  }

  return {
    marketId:            `${assetSymbol}-${platformName}-${numericMarketId}`,
    numericMarketId,
    tokenId,
    underlying:          assetSymbol,
    venue:               platformName,
    fixedRate:           markApr,
    currentFundingRate:  floatingApr,
    maturityDays:        daysToMaturity,
    collateralAsset:     collateral,
    totalLiquidity:      notionalOI,
    marketAcc,
  } as any;
}

// ---------------------------------------------------------------------------
// Static mock fallback (paper trading without on-chain access)
// ---------------------------------------------------------------------------

function getMockMarkets(): (BorosMarket & { numericMarketId: number; marketAcc: string })[] {
  // Mock markets mirror live Boros on-chain market IDs and current rates (2026-03-01).
  // Rates refreshed from live SDK: exchange.getMarkets({ isWhitelisted: true })
  // In live mode (DRY_RUN=false) the SDK bridge returns real on-chain data directly.
  //
  // Collateral (confirmed via getAssets() tokenId mapping):
  //   BTC-Hyperliquid  (ID 60): USDT  (tokenId=3)
  //   ETH-Hyperliquid  (ID 41): WETH  (tokenId=2)
  //   SOL-Hyperliquid  (ID 58): USDT  (tokenId=3)
  //   XAU-Hyperliquid  (ID 64): USDT  (tokenId=3)  — Gold/GOLDUSDC, exceptional carry
  return [
    // BTC-Hyperliquid (BTCUSDC): live fixed=4.90%, float=0.49%
    // Edge for SHORT YU = 4.41% = 441bps — valid carry trade
    {
      marketId: 'YU-BTC-HL-14D', numericMarketId: 60,
      underlying: 'BTC', venue: 'Hyperliquid',
      fixedRate: 0.049, currentFundingRate: 0.005,
      maturityDays: 14, collateralAsset: 'USDT', totalLiquidity: 2500000,
      marketAcc: '0x0000000000000000000000000000000000000060',
    },
    // ETH-Hyperliquid (ETHUSDC): live fixed=5.30%, float=10.95%
    // float > fixed -> SHORT YU loses. LONG YU is the signal here.
    // Collateral: WETH.
    {
      marketId: 'YU-ETH-HL-14D', numericMarketId: 41,
      underlying: 'ETH', venue: 'Hyperliquid',
      fixedRate: 0.053, currentFundingRate: 0.110,
      maturityDays: 14, collateralAsset: 'WETH', totalLiquidity: 1800000,
      marketAcc: '0x0000000000000000000000000000000000000041',
    },
    // SOL-Hyperliquid (SOLUSDC): live fixed=-4.13%, float=-4.24%
    // Both negative, edge = 0.11% = 11bps — below MIN_EDGE, no trade.
    // Rates updated to reflect reality and prevent false loop signals.
    {
      marketId: 'YU-SOL-HL-14D', numericMarketId: 58,
      underlying: 'SOL', venue: 'Hyperliquid',
      fixedRate: -0.041, currentFundingRate: -0.042,
      maturityDays: 14, collateralAsset: 'USDT', totalLiquidity: 600000,
      marketAcc: '0x0000000000000000000000000000000000000058',
    },
    // XAU-Hyperliquid (GOLDUSDC): live fixed=12.99%, float=-4.57%
    // Edge for SHORT YU = 12.99% - (-4.57%) = 17.56% = 1756bps — EXCEPTIONAL carry.
    // Collateral: USDT.
    {
      marketId: 'YU-XAU-HL-14D', numericMarketId: 64,
      underlying: 'XAU', venue: 'Hyperliquid',
      fixedRate: 0.1299, currentFundingRate: -0.046,
      maturityDays: 14, collateralAsset: 'USDT', totalLiquidity: 500000,
      marketAcc: '0x0000000000000000000000000000000000000064',
    },
  ];
}

// ---------------------------------------------------------------------------
// Routes
// ---------------------------------------------------------------------------

app.get('/health', (_req: Request, res: Response) => {
  res.json({ status: 'ok', mode: sdkMode, timestamp: Date.now() });
});

/** GET /markets — list all available Boros YU markets */
app.get('/markets', async (_req: Request, res: Response<ApiResponse<any[]>>) => {
  try {
    if (sdkMode === 'live' && exchange) {
      const result = await exchange.getMarkets({ isWhitelisted: true, limit: 100 });
      const markets = result.results.map(sdkMarketToBorosMarket);
      return res.json({ success: true, data: markets });
    }

    // Mock fallback
    const mockMarkets = getMockMarkets();
    return res.json({ success: true, data: mockMarkets });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/** GET /market/:marketId — get a specific market by string ID */
app.get('/market/:marketId', async (req: Request, res: Response<ApiResponse<any>>) => {
  try {
    const { marketId } = req.params;

    if (sdkMode === 'live' && exchange) {
      const result  = await exchange.getMarkets({ isWhitelisted: true, limit: 100 });
      const markets = result.results.map(sdkMarketToBorosMarket);
      const found   = markets.find(m => m.marketId === marketId);
      if (!found) {
        return res.status(404).json({ success: false, error: 'Market not found' });
      }
      return res.json({ success: true, data: found });
    }

    const found = getMockMarkets().find(m => m.marketId === marketId);
    if (!found) {
      return res.status(404).json({ success: false, error: 'Market not found' });
    }
    return res.json({ success: true, data: found });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/**
 * GET /market-data/:numericMarketId — live APR and best bid/ask tick data.
 * Useful for monitoring position health and choosing limit ticks.
 */
app.get('/market-data/:numericMarketId', async (req: Request, res: Response<ApiResponse<any>>) => {
  try {
    const numericId = parseInt(req.params.numericMarketId, 10);
    if (isNaN(numericId)) {
      return res.status(400).json({ success: false, error: 'numericMarketId must be an integer' });
    }

    if (sdkMode === 'live' && exchange) {
      const result  = await exchange.getMarkets({ isWhitelisted: true, limit: 100 });
      const market  = result.results.find(m => m.marketId === numericId);
      if (!market) {
        return res.status(404).json({ success: false, error: 'Market not found' });
      }
      return res.json({
        success: true,
        data: {
          marketId:        market.marketId,
          floatingApr:     market.data?.floatingApr   ?? null,
          markApr:         market.data?.markApr        ?? null,
          impliedApr:      market.data?.ammImpliedApr  ?? market.data?.markApr ?? null,
          bestBidApr:      market.data?.bestBid        ?? null,
          bestAskApr:      market.data?.bestAsk        ?? null,
          ammImpliedApr:   market.data?.ammImpliedApr  ?? null,
          notionalOI:      market.data?.notionalOI     ?? null,
        }
      });
    }

    // Mock fallback — return stub data
    const mock = getMockMarkets().find(m => m.numericMarketId === numericId);
    if (!mock) {
      return res.status(404).json({ success: false, error: 'Market not found' });
    }
    return res.json({
      success: true,
      data: {
        marketId:        numericId,
        floatingApr:     mock.currentFundingRate,
        markApr:         mock.fixedRate,
        impliedApr:      mock.fixedRate,
        bestBidApr:      null,
        bestAskApr:      null,
        ammImpliedApr:   null,
        notionalOI:      mock.totalLiquidity,
      }
    });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/**
 * GET /order-book/:numericMarketId — live order book depth (bids and asks by APR).
 *
 * Returns the full order book for a market with 0.001 tick size.
 * In mock mode returns empty arrays so callers can handle it gracefully.
 * Used by the signal generator to check bid/ask spread before entry.
 */
app.get('/order-book/:numericMarketId', async (req: Request, res: Response<ApiResponse<any>>) => {
  try {
    const numericId = parseInt(req.params.numericMarketId, 10);
    if (isNaN(numericId)) {
      return res.status(400).json({ success: false, error: 'numericMarketId must be an integer' });
    }

    if (sdkMode === 'live' && exchange) {
      const ob = await exchange.getOrderBook({ marketId: numericId, tickSize: 0.001 });
      return res.json({ success: true, data: ob });
    }

    // Mock fallback — empty book; Python side treats null bid/ask as no-spread-data
    return res.json({ success: true, data: { bids: [], asks: [], marketId: numericId } });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/**
 * POST /open-position — place a Boros YU order.
 *
 * Body: {
 *   marketId (string), numericMarketId, marketAcc, side,
 *   collateral      — USDC collateral (initial margin) to commit
 *   impliedApr      — market implied APR at order time (used to size notional)
 *   maturityDays    — days to YU market maturity (default 14)
 *   leverage        — leverage to apply (default 2)
 *   size            — DEPRECATED: legacy alias for collateral; ignored if collateral is set
 *   maxFixedRate?, slippage?
 * }
 *
 * Boros notional formula:
 *   notional = (collateral × leverage) / (maturityDays/365 × impliedApr)
 * The notional (in USDC × 1e6 BigInt) is what gets passed to placeOrder(size).
 */
app.post('/open-position', async (req: Request, res: Response<ApiResponse<Position>>) => {
  try {
    const request: OpenPositionRequest & {
      numericMarketId?: number;
      marketAcc?: string;
      slippage?: number;
      impliedApr?: number;
      maturityDays?: number;
      leverage?: number;
    } = req.body;

    if (!request.marketId || !request.side || !request.collateral) {
      return res.status(400).json({
        success: false,
        error: 'Missing required fields: marketId, side, collateral',
      });
    }

    // Derive Boros notional from collateral using the Boros initial margin formula:
    //   initial_margin = (notional × time_years × implied_apr) / leverage
    //   => notional    = (collateral × leverage) / (time_years × implied_apr)
    const collateral   = request.collateral;
    const impliedApr   = request.impliedApr   ?? 0.14;
    const maturityDays = request.maturityDays ?? 14;
    const leverage     = request.leverage     ?? 2;
    const timeYears    = maturityDays / 365;
    const notionalUSD  = (impliedApr > 0 && timeYears > 0)
      ? (collateral * leverage) / (timeYears * impliedApr)
      : collateral;  // degenerate fallback

    if (sdkMode === 'live' && exchange) {
      if (!request.numericMarketId || !request.marketAcc) {
        return res.status(400).json({
          success: false,
          error: 'Live mode requires numericMarketId and marketAcc from /markets response',
        });
      }

      const sdkSide = request.side === 'LONG' ? Side.LONG : Side.SHORT;
      // size = notional in USDC (6 decimals) — NOT the collateral
      const sizeUSDC = BigInt(Math.round(notionalUSD * 1_000_000));

      // limitTick controls the worst acceptable APR for the order:
      // OPEN SHORT YU (selling YU): limitTick=0 means accept any rate (market order)
      // OPEN LONG YU (buying YU):   limitTick=32767 means accept any rate (market order)
      const openLimitTick = sdkSide === Side.SHORT ? 0 : 32767;

      const tx = await exchange.placeOrder({
        marketAcc:  request.marketAcc as `0x${string}`,
        marketId:   request.numericMarketId,
        side:       sdkSide,
        size:       sizeUSDC,
        limitTick:  openLimitTick,
        tif:        TimeInForce.IMMEDIATE_OR_CANCEL,
        slippage:   request.slippage ?? Exchange.DEFAULT_SLIPPAGE,
      });

      const position: Position = {
        positionId:      `pos_${Date.now()}`,
        marketId:        request.marketId,
        side:            request.side,
        size:            notionalUSD,       // notional, not collateral
        entryFixedRate:  request.maxFixedRate ?? 0,
        margin:          collateral,        // actual USDC deposited
        unrealizedPnl:   0,
        openTime:        Date.now(),
      };
      positionStore.set(position.positionId, position);

      return res.json({ success: true, data: position });
    }

    // Mock/paper-trade fallback — record notional for informational purposes
    const position: Position = {
      positionId:     `pos_${Date.now()}`,
      marketId:       request.marketId,
      side:           request.side,
      size:           notionalUSD,        // notional
      entryFixedRate: request.maxFixedRate ?? impliedApr,
      margin:         collateral,
      unrealizedPnl:  0,
      openTime:       Date.now(),
    };
    positionStore.set(position.positionId, position);

    return res.json({ success: true, data: position });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/**
 * POST /close-position — close an active Boros YU position.
 *
 * Body (live mode): { positionId, numericMarketId?, marketAcc?, side?, size? }
 */
app.post('/close-position', async (req: Request, res: Response<ApiResponse<{ closed: boolean; pnl: number }>>) => {
  try {
    const request: ClosePositionRequest & {
      numericMarketId?: number;
      marketAcc?: string;
      size?: number;
    } = req.body;

    if (!request.positionId) {
      return res.status(400).json({ success: false, error: 'Missing positionId' });
    }

    const position = positionStore.get(request.positionId);
    if (!position) {
      return res.status(404).json({ success: false, error: 'Position not found' });
    }

    if (sdkMode === 'live' && exchange) {
      if (!request.numericMarketId || !request.marketAcc) {
        return res.status(400).json({
          success: false,
          error: 'Live mode requires numericMarketId and marketAcc to close position',
        });
      }

      const sdkSide = position.side === 'LONG' ? Side.LONG : Side.SHORT;
      const sizeUSDC = BigInt(Math.round((request.size ?? position.size) * 1_000_000));

      // For closing a SHORT (buying back YU): limitTick is the maximum APR tick
      // we'll pay. Use 32767 (max int16) so the IOC order fills at any available
      // market rate rather than failing immediately with limitTick = 0.
      // For closing a LONG (selling back YU): limitTick is the minimum APR tick
      // we'll accept. Use 0 so we accept any rate (market order behaviour).
      const closeLimitTick = sdkSide === Side.SHORT ? 32767 : 0;

      await exchange.closeActivePositions({
        marketAcc:  request.marketAcc as `0x${string}`,
        marketId:   request.numericMarketId,
        side:       sdkSide,
        size:       sizeUSDC,
        limitTick:  closeLimitTick,
        tif:        TimeInForce.IMMEDIATE_OR_CANCEL,
        slippage:   Exchange.DEFAULT_SLIPPAGE,
      });

      // closeActivePositions succeeded — now safe to remove from in-memory store
      positionStore.delete(request.positionId);

      // Try to fetch real PNL from on-chain state post-close
      let realPnl = position.unrealizedPnl;
      try {
        const collaterals = await exchange.getCollaterals({});
        // After close, the position should be gone — but cumulative PNL may be available
        // For now, return the unrealized PNL we had; Python side will reconcile
      } catch (pnlErr) {
        console.warn(`[Close] Could not fetch post-close PNL: ${pnlErr}`);
      }

      return res.json({ success: true, data: { closed: true, pnl: realPnl, onChainConfirmed: true } });
    }

    // Mock/paper-trade fallback — P&L is tracked by Python side
    const closingPnl = position.unrealizedPnl;
    positionStore.delete(request.positionId);

    return res.json({ success: true, data: { closed: true, pnl: closingPnl } });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/** GET /positions — all tracked open positions (in-memory cache) */
app.get('/positions', (_req: Request, res: Response<ApiResponse<Position[]>>) => {
  try {
    res.json({ success: true, data: Array.from(positionStore.values()) });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/**
 * GET /positions/live — on-chain positions with real PNL from Boros.
 *
 * Calls exchange.getCollaterals() which returns per-market position data
 * including unrealisedPnl, rateSettlementPnl, margins, and positionValue.
 * This is the source of truth for PNL — matches what the Boros UI shows.
 *
 * Response: { positions: [{marketId, side, notionalSize, unrealisedPnl,
 *   rateSettlementPnl, sinceOpenRateSettlementPnl, initialMargin, maintMargin,
 *   marginRatio, netBalance, availableBalance, markApr, liquidationApr, fixedApr,
 *   settledPosition, remainingPosition}] }
 */
app.get('/positions/live', async (_req: Request, res: Response<ApiResponse<any>>) => {
  try {
    if (sdkMode !== 'live' || !exchange) {
      return res.json({ success: true, data: { positions: [], mode: 'mock' } });
    }

    const collaterals = await exchange.getCollaterals({});
    const positions: any[] = [];

    for (const coll of (collaterals as any).collaterals ?? []) {
      // Process isolated positions
      for (const iso of coll.isolatedPositions ?? []) {
        for (const mp of iso.marketPositions ?? []) {
          // Skip positions with zero notional (no active position)
          const notionalSize = mp.notionalSize ?? '0';
          if (notionalSize === '0' || notionalSize === '') continue;

          positions.push({
            marketAcc:                    iso.marketAcc ?? '',
            isCross:                      iso.isCross ?? false,
            tokenId:                      coll.tokenId ?? 0,
            marketId:                     mp.marketId,
            side:                         mp.side === 0 ? 'LONG' : 'SHORT',
            notionalSize:                 notionalSize,
            unrealisedPnl:                mp.pnl?.unrealisedPnl ?? '0',
            rateSettlementPnl:            mp.pnl?.rateSettlementPnl ?? '0',
            sinceOpenRateSettlementPnl:   mp.pnl?.sinceOpenRateSettlementPnl ?? '0',
            initialMargin:                mp.initialMargin ?? '0',
            maintMargin:                  mp.maintMargin ?? '0',
            marginRatio:                  iso.marginRatio ?? 0,
            netBalance:                   iso.netBalance ?? '0',
            availableBalance:             iso.availableBalance ?? '0',
            markApr:                      mp.markApr ?? 0,
            liquidationApr:               mp.liquidationApr ?? 0,
            fixedApr:                     mp.fixedApr ?? 0,
            impliedApr:                   mp.impliedApr ?? 0,
            settledPosition:              mp.positionValue?.settledPosition ?? '0',
            remainingPosition:            mp.positionValue?.remainingPosition ?? '0',
            settledProgressPercentage:    mp.settledProgressPercentage ?? 0,
          });
        }
      }
      // Process cross positions
      const cross = coll.crossPosition;
      if (cross) {
        for (const mp of cross.marketPositions ?? []) {
          const notionalSize = mp.notionalSize ?? '0';
          if (notionalSize === '0' || notionalSize === '') continue;

          positions.push({
            marketAcc:                    cross.marketAcc ?? '',
            isCross:                      true,
            tokenId:                      coll.tokenId ?? 0,
            marketId:                     mp.marketId,
            side:                         mp.side === 0 ? 'LONG' : 'SHORT',
            notionalSize:                 notionalSize,
            unrealisedPnl:                mp.pnl?.unrealisedPnl ?? '0',
            rateSettlementPnl:            mp.pnl?.rateSettlementPnl ?? '0',
            sinceOpenRateSettlementPnl:   mp.pnl?.sinceOpenRateSettlementPnl ?? '0',
            initialMargin:                mp.initialMargin ?? '0',
            maintMargin:                  mp.maintMargin ?? '0',
            marginRatio:                  cross.marginRatio ?? 0,
            netBalance:                   cross.netBalance ?? '0',
            availableBalance:             cross.availableBalance ?? '0',
            markApr:                      mp.markApr ?? 0,
            liquidationApr:               mp.liquidationApr ?? 0,
            fixedApr:                     mp.fixedApr ?? 0,
            impliedApr:                   mp.impliedApr ?? 0,
            settledPosition:              mp.positionValue?.settledPosition ?? '0',
            remainingPosition:            mp.positionValue?.remainingPosition ?? '0',
            settledProgressPercentage:    mp.settledProgressPercentage ?? 0,
          });
        }
      }
    }

    return res.json({ success: true, data: { positions } });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/** GET /position/:positionId — single position */
app.get('/position/:positionId', (req: Request, res: Response<ApiResponse<Position>>) => {
  try {
    const position = positionStore.get(req.params.positionId);
    if (!position) {
      return res.status(404).json({ success: false, error: 'Position not found' });
    }
    return res.json({ success: true, data: position });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/**
 * GET /collateral — on-chain collateral deposited in Boros per token/market.
 *
 * Live mode: calls exchange.getCollaterals() for real deposited balances.
 * Mock mode: returns the static per-market collateral amounts from mock market defs.
 * Used by the Python side to know actual capital-at-risk before going live.
 */
app.get('/collateral', async (_req: Request, res: Response<ApiResponse<any>>) => {
  try {
    if (sdkMode === 'live' && exchange) {
      const collaterals = await exchange.getCollaterals({});
      return res.json({ success: true, data: collaterals });
    }

    // Mock: return collateral breakdown from mock market definitions
    const mockCollateral = getMockMarkets().map(m => ({
      marketId:        m.numericMarketId,
      underlying:      m.underlying,
      collateralAsset: m.collateralAsset,
      depositedAmount: m.totalLiquidity,
      note:            'mock value — start SDK in live mode for real on-chain data',
    }));
    return res.json({ success: true, data: mockCollateral });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

/**
 * GET /raw-market/:numericMarketId — full raw SDK market object (live mode only).
 *
 * Returns the complete market object from exchange.getMarkets(), including all
 * metadata, imData, and data fields. Used for oracle inspection and debugging.
 */
app.get('/raw-market/:numericMarketId', async (req: Request, res: Response<ApiResponse<any>>) => {
  try {
    const numericId = parseInt(req.params.numericMarketId, 10);
    if (isNaN(numericId)) {
      return res.status(400).json({ success: false, error: 'numericMarketId must be an integer' });
    }

    if (sdkMode === 'live' && exchange) {
      const result = await exchange.getMarkets({ isWhitelisted: true, limit: 100 });
      const market = result.results.find((m: any) => m.marketId === numericId);
      if (!market) {
        return res.status(404).json({ success: false, error: 'Market not found' });
      }
      return res.json({ success: true, data: market });
    }

    const mock = getMockMarkets().find(m => m.numericMarketId === numericId);
    if (!mock) {
      return res.status(404).json({ success: false, error: 'Market not found in mock' });
    }
    return res.json({ success: true, data: { mock: true, market: mock } });
  } catch (error) {
    res.status(500).json({ success: false, error: sanitizeError(error, 'Request') });
  }
});

// ---------------------------------------------------------------------------
// Start
// ---------------------------------------------------------------------------

// Bind to localhost only — never expose the bridge to the network
app.listen(PORT, '127.0.0.1', () => {
  console.log(`Boros SDK Bridge running on 127.0.0.1:${PORT} [mode: ${sdkMode}]`);
  console.log(`Auth: ${SDK_BRIDGE_API_KEY ? 'API key required' : 'DISABLED (set SDK_BRIDGE_API_KEY to enable)'}`);
  console.log(`Health: http://127.0.0.1:${PORT}/health`);
  console.log(`Markets: http://127.0.0.1:${PORT}/markets`);
});
