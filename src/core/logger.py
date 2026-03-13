"""
Data Collection Logger for Boros Trader
Tracks all signals, funding rates, trades, and performance metrics
"""

import json
import csv
import time
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, asdict
import threading

from ..config.settings import DATA_DIR


@dataclass
class SignalLog:
    """Log entry for a generated signal"""
    timestamp: float
    asset: str
    signal_type: str
    confidence: float
    vol_ratio: float
    vol_regime: str
    current_price: float
    current_funding_apr: float
    boros_fixed_rate: float
    predicted_funding_apr: float
    edge_bps: float
    direction_bias: float
    reasoning: str
    synth_calls_used: int
    
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FundingRateLog:
    """Log entry for funding rate snapshot"""
    timestamp: float
    asset: str
    venue: str
    funding_rate_1h: float
    funding_rate_annualized: float
    direction: str
    
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TradeLog:
    """Log entry for executed trades"""
    timestamp: float
    trade_type: str  # 'OPEN', 'CLOSE', 'FLIP'
    asset: str
    side: str  # 'LONG' or 'SHORT'
    size_usd: float        # Collateral / initial margin
    notional_usd: float    # Boros YU notional (what the collateral controls)
    maturity_days: int     # Days to YU market maturity at open
    entry_funding: float
    predicted_funding: float
    boros_fixed_rate: float
    exit_funding: Optional[float] = None
    pnl_usd: Optional[float] = None
    exit_reason: Optional[str] = None
    hold_duration_hours: Optional[float] = None
    venue: str = ""  # Which venue this trade was on
    market_id: str = ""  # Boros market ID

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


@dataclass
class PortfolioSnapshot:
    """Portfolio state snapshot"""
    timestamp: float
    total_capital: float
    total_exposure_usd: float
    exposure_pct: float
    open_positions: int
    unrealized_pnl: float
    synth_calls_today: int
    per_position_pnl: Optional[str] = None  # JSON: {"BTC": 12.34, "ETH": -5.67}
    
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class SynthSnapshot:
    """Full raw Synth API response snapshot.

    Archived every time a Synth call is made (1h cadence for "low" 24h
    forecast, 30-min cadence for "high" 1h forecast when active).
    Accumulated over time this dataset enables:
      - Empirical tuning of direction_bias / spread thresholds
      - Future backtesting that includes Synth signals
      - Accuracy analysis of Synth vol forecasts vs realised funding moves
    """
    timestamp: float
    asset: str
    prompt_name: str             # "low" = 24h forecast | "high" = 1h forecast

    # --- Volatility forecast ---
    current_price: float
    forecast_future_avg_vol: float
    forecast_past_avg_vol: float
    realized_avg_vol: float
    vol_ratio: float             # forecast_future / realized
    vol_regime: str              # "expanding" | "stable" | "contracting"

    # --- Price prediction percentiles ---
    p5: Optional[float]          # 5th percentile predicted price (downside tail)
    p25: Optional[float]         # 25th percentile predicted price
    p50: Optional[float]         # median predicted price
    p75: Optional[float]         # 75th percentile predicted price
    p95: Optional[float]         # 95th percentile predicted price (upside tail)
    direction_bias: float        # (p50 - price) / price * 10, clamped [-1, +1]
    spread_pct: Optional[float]  # (p75 - p25) / price * 100

    # --- Liquidation cluster summary ---
    liq_clusters_count: int          # high-prob clusters within 2% of price
    liq_max_long_prob: float         # highest long-liq probability seen
    liq_max_short_prob: float        # highest short-liq probability seen
    liq_nearest_pct: Optional[float] # nearest cluster's price-change %
    liq_clusters_json: Optional[str] # JSON-encoded list of {pct_change, direction, probability}

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class DataLogger:
    """
    Comprehensive data logger for Boros Trader
    - CSV files for easy analysis in Excel/pandas
    - JSON files for structured data
    - Thread-safe logging
    """
    
    def __init__(self):
        self.data_dir = DATA_DIR / "boros_logs"
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # Each session gets its own timestamped directory so multiple runs
        # never share/clobber the same CSV files.
        now = datetime.now()
        self.session_date = now.strftime("%Y%m%d")
        self.session_id   = now.strftime("%Y%m%d_%H%M%S")
        self.session_dir  = self.data_dir / self.session_id
        self.session_dir.mkdir(exist_ok=True)
        
        # File paths
        self.signals_file = self.session_dir / "signals.csv"
        self.funding_file = self.session_dir / "funding_rates.csv"
        self.trades_file = self.session_dir / "trades.csv"
        self.portfolio_file = self.session_dir / "portfolio.csv"
        self.summary_file = self.session_dir / "summary.json"
        # Synth raw snapshots — one row per API call, accumulated for future analysis
        self.synth_file = self.data_dir / "synth_snapshots.csv"
        
        # Thread lock
        self._lock = threading.Lock()
        
        # Initialize CSV files with headers
        self._init_csv_files()
        
        # In-memory history for quick access
        self.funding_history: Dict[str, List[FundingRateLog]] = {}
        self.trade_history: List[TradeLog] = []
        self.signal_history: List[SignalLog] = []
        
    def _init_csv_files(self):
        """Initialize CSV files with headers if they don't exist"""
        
        # Signals CSV
        if not self.signals_file.exists():
            with open(self.signals_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    'timestamp', 'datetime', 'asset', 'signal_type', 'confidence',
                    'vol_ratio', 'vol_regime', 'current_price', 'current_funding_apr',
                    'boros_fixed_rate', 'predicted_funding_apr', 'edge_bps',
                    'direction_bias', 'reasoning', 'synth_calls_used'
                ])
        
        # Funding rates CSV
        if not self.funding_file.exists():
            with open(self.funding_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    'timestamp', 'datetime', 'asset', 'venue',
                    'funding_rate_1h', 'funding_rate_annualized', 'direction'
                ])
        
        # Trades CSV
        if not self.trades_file.exists():
            with open(self.trades_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    'timestamp', 'datetime', 'trade_type', 'asset', 'side',
                    'size_usd', 'notional_usd', 'maturity_days',
                    'entry_funding', 'predicted_funding', 'boros_fixed_rate',
                    'exit_funding', 'pnl_usd', 'exit_reason', 'hold_duration_hours',
                    'venue', 'market_id'
                ])
        
        # Portfolio CSV
        if not self.portfolio_file.exists():
            with open(self.portfolio_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    'timestamp', 'datetime', 'total_capital', 'total_exposure_usd',
                    'exposure_pct', 'open_positions', 'unrealized_pnl',
                    'synth_calls_today', 'per_position_pnl'
                ])

        # Synth snapshots CSV — shared across all sessions (appended forever)
        # If the file exists but lacks the new columns, rename it and start fresh
        # so downstream tools always see a consistent schema.
        _synth_header = [
            'timestamp', 'datetime', 'asset', 'prompt_name',
            'current_price',
            'forecast_future_avg_vol', 'forecast_past_avg_vol', 'realized_avg_vol',
            'vol_ratio', 'vol_regime',
            'p5', 'p25', 'p50', 'p75', 'p95',
            'direction_bias', 'spread_pct',
            'liq_clusters_count', 'liq_max_long_prob', 'liq_max_short_prob',
            'liq_nearest_pct', 'liq_clusters_json',
        ]
        if self.synth_file.exists():
            with open(self.synth_file, 'r') as f:
                first_line = f.readline().strip()
            if 'p5' not in first_line:
                import shutil
                archive = self.synth_file.with_suffix('.csv.bak')
                shutil.copy2(self.synth_file, archive)
                with open(self.synth_file, 'w', newline='') as f:
                    csv.writer(f).writerow(_synth_header)
        if not self.synth_file.exists():
            with open(self.synth_file, 'w', newline='') as f:
                csv.writer(f).writerow(_synth_header)

        # Per-session copy so each session dir is self-contained for analysis
        self.session_synth_file = self.session_dir / "synth_snapshots.csv"
        if not self.session_synth_file.exists():
            with open(self.session_synth_file, 'w', newline='') as f:
                csv.writer(f).writerow(_synth_header)
    
    def log_signal(self, signal: SignalLog):
        """Log a trading signal"""
        with self._lock:
            self.signal_history.append(signal)
            
            with open(self.signals_file, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    signal.timestamp,
                    datetime.fromtimestamp(signal.timestamp).isoformat(),
                    signal.asset,
                    signal.signal_type,
                    f"{signal.confidence:.4f}",
                    f"{signal.vol_ratio:.4f}",
                    signal.vol_regime,
                    f"{signal.current_price:.2f}",
                    f"{signal.current_funding_apr:.6f}",
                    f"{signal.boros_fixed_rate:.6f}",
                    f"{signal.predicted_funding_apr:.6f}",
                    f"{signal.edge_bps:.2f}",
                    f"{signal.direction_bias:.4f}",
                    signal.reasoning,
                    signal.synth_calls_used
                ])
    
    def log_funding_rate(self, funding: FundingRateLog):
        """Log a funding rate snapshot"""
        with self._lock:
            # Add to history
            key = f"{funding.asset}_{funding.venue}"
            if key not in self.funding_history:
                self.funding_history[key] = []
            self.funding_history[key].append(funding)
            
            # Keep only last 1000 entries per asset/venue
            if len(self.funding_history[key]) > 1000:
                self.funding_history[key] = self.funding_history[key][-1000:]
            
            # Write to CSV
            with open(self.funding_file, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    funding.timestamp,
                    datetime.fromtimestamp(funding.timestamp).isoformat(),
                    funding.asset,
                    funding.venue,
                    f"{funding.funding_rate_1h:.10f}",
                    f"{funding.funding_rate_annualized:.6f}",
                    funding.direction
                ])
    
    def log_trade(self, trade: TradeLog):
        """Log a trade execution"""
        with self._lock:
            self.trade_history.append(trade)

            with open(self.trades_file, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    trade.timestamp,
                    datetime.fromtimestamp(trade.timestamp).isoformat(),
                    trade.trade_type,
                    trade.asset,
                    trade.side,
                    f"{trade.size_usd:.2f}",
                    f"{trade.notional_usd:.2f}",
                    trade.maturity_days,
                    f"{trade.entry_funding:.6f}" if trade.entry_funding else "",
                    f"{trade.predicted_funding:.6f}" if trade.predicted_funding else "",
                    f"{trade.boros_fixed_rate:.6f}" if trade.boros_fixed_rate else "",
                    f"{trade.exit_funding:.6f}" if trade.exit_funding else "",
                    f"{trade.pnl_usd:.6f}" if trade.pnl_usd is not None else "",
                    trade.exit_reason or "",
                    f"{trade.hold_duration_hours:.4f}" if trade.hold_duration_hours else "",
                    trade.venue or "",
                    trade.market_id or "",
                ])
    
    def log_portfolio(self, snapshot: PortfolioSnapshot):
        """Log portfolio snapshot"""
        with self._lock:
            with open(self.portfolio_file, 'a', newline='') as f:
                writer = csv.writer(f)
                writer.writerow([
                    snapshot.timestamp,
                    datetime.fromtimestamp(snapshot.timestamp).isoformat(),
                    f"{snapshot.total_capital:.2f}",
                    f"{snapshot.total_exposure_usd:.2f}",
                    f"{snapshot.exposure_pct:.4f}",
                    snapshot.open_positions,
                    f"{snapshot.unrealized_pnl:.6f}",
                    snapshot.synth_calls_today,
                    snapshot.per_position_pnl or "",
                ])
    
    def log_synth_snapshot(self, snap: 'SynthSnapshot'):
        """Append a full Synth API snapshot to both the global and session-scoped CSVs.

        Global file: data/boros_logs/synth_snapshots.csv — accumulates forever.
        Session file: data/boros_logs/<session>/synth_snapshots.csv — per-session analysis.
        """
        row = [
            snap.timestamp,
            datetime.fromtimestamp(snap.timestamp).isoformat(),
            snap.asset,
            snap.prompt_name,
            f"{snap.current_price:.2f}",
            f"{snap.forecast_future_avg_vol:.6f}",
            f"{snap.forecast_past_avg_vol:.6f}",
            f"{snap.realized_avg_vol:.6f}",
            f"{snap.vol_ratio:.4f}",
            snap.vol_regime,
            f"{snap.p5:.2f}" if snap.p5 is not None else "",
            f"{snap.p25:.2f}" if snap.p25 is not None else "",
            f"{snap.p50:.2f}" if snap.p50 is not None else "",
            f"{snap.p75:.2f}" if snap.p75 is not None else "",
            f"{snap.p95:.2f}" if snap.p95 is not None else "",
            f"{snap.direction_bias:.4f}",
            f"{snap.spread_pct:.2f}" if snap.spread_pct is not None else "",
            snap.liq_clusters_count,
            f"{snap.liq_max_long_prob:.4f}",
            f"{snap.liq_max_short_prob:.4f}",
            f"{snap.liq_nearest_pct:.4f}" if snap.liq_nearest_pct is not None else "",
            snap.liq_clusters_json or "",
        ]
        with self._lock:
            for fpath in (self.synth_file, self.session_synth_file):
                with open(fpath, 'a', newline='') as f:
                    csv.writer(f).writerow(row)

    def get_funding_history(self, asset: str, venue: str, 
                           hours: int = 24) -> List[FundingRateLog]:
        """Get funding rate history for an asset"""
        key = f"{asset}_{venue}"
        if key not in self.funding_history:
            return []
        
        cutoff = time.time() - (hours * 3600)
        return [f for f in self.funding_history[key] if f.timestamp > cutoff]
    
    def get_last_funding(self, asset: str, venue: str) -> Optional[FundingRateLog]:
        """Get most recent funding rate for an asset"""
        key = f"{asset}_{venue}"
        if key not in self.funding_history or not self.funding_history[key]:
            return None
        return self.funding_history[key][-1]
    
    def get_open_trades(self) -> List[TradeLog]:
        """Get all open trades (no exit_funding)"""
        return [t for t in self.trade_history if t.exit_funding is None]
    
    def get_trade_stats(self) -> Dict[str, Any]:
        """Get trading statistics"""
        closed_trades = [t for t in self.trade_history if t.pnl_usd is not None]
        
        if not closed_trades:
            return {
                'total_trades': 0,
                'winning_trades': 0,
                'losing_trades': 0,
                'total_pnl': 0.0,
                'avg_pnl': 0.0,
                'win_rate': 0.0,
                'avg_hold_time': 0.0
            }
        
        total_pnl = sum(t.pnl_usd for t in closed_trades)
        winning = [t for t in closed_trades if t.pnl_usd > 0]
        losing = [t for t in closed_trades if t.pnl_usd <= 0]
        
        hold_times = [t.hold_duration_hours for t in closed_trades 
                     if t.hold_duration_hours is not None]
        
        return {
            'total_trades': len(closed_trades),
            'winning_trades': len(winning),
            'losing_trades': len(losing),
            'total_pnl': total_pnl,
            'avg_pnl': total_pnl / len(closed_trades),
            'win_rate': len(winning) / len(closed_trades) * 100,
            'avg_hold_time': sum(hold_times) / len(hold_times) if hold_times else 0.0
        }
    
    def write_summary(self, additional_data: Dict[str, Any] = None):
        """Write summary JSON file"""
        summary = {
            'session_date': self.session_date,
            'generated_at': datetime.now().isoformat(),
            'trade_stats': self.get_trade_stats(),
            'signal_count': len(self.signal_history),
            'funding_snapshots': sum(len(v) for v in self.funding_history.values()),
            'files': {
                'signals': str(self.signals_file),
                'funding': str(self.funding_file),
                'trades': str(self.trades_file),
                'portfolio': str(self.portfolio_file)
            }
        }
        
        if additional_data:
            summary.update(additional_data)
        
        with open(self.summary_file, 'w') as f:
            json.dump(summary, f, indent=2)
        
        return summary
    
    def get_log_paths(self) -> Dict[str, Path]:
        """Get paths to all log files"""
        return {
            'signals': self.signals_file,
            'funding': self.funding_file,
            'trades': self.trades_file,
            'portfolio': self.portfolio_file,
            'summary': self.summary_file,
            'session_dir': self.session_dir
        }
