/**
 * TypeScript interfaces for Boros SDK bridge
 */

export interface BorosMarket {
  marketId: string;
  underlying: string;
  venue: string;
  fixedRate: number;
  currentFundingRate: number;
  maturityDays: number;
  collateralAsset: string;
  totalLiquidity: number;
}

export interface Position {
  positionId: string;
  marketId: string;
  side: 'LONG' | 'SHORT';  // LONG = pay fixed receive floating, SHORT = receive fixed pay floating
  size: number;
  entryFixedRate: number;
  margin: number;
  unrealizedPnl: number;
  openTime: number;
}

export interface OpenPositionRequest {
  marketId: string;
  side: 'LONG' | 'SHORT';
  size: number;
  maxFixedRate?: number;
  collateral: number;
}

export interface ClosePositionRequest {
  positionId: string;
  size?: number;  // Optional: partial close
}

export interface ApiResponse<T> {
  success: boolean;
  data?: T;
  error?: string;
}
