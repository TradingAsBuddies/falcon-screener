#!/usr/bin/env python3
"""
Multi-Profile Screener

Runs multiple screener profiles and merges results.
Integrates with existing FinvizScraper and AIAgentManager.
"""

import os
import sys
import json
import datetime
import pytz
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional
import logging

# Import from falcon-core and local modules
from falcon_core import get_db_manager, get_finviz_client
from falcon_screener.profile_manager import ProfileManager, ScreenerProfile

logger = logging.getLogger(__name__)


@dataclass
class ScreenResult:
    """Result from a single profile screening run"""
    profile_id: int
    profile_name: str
    theme: str
    run_type: str
    timestamp: str
    stocks_found: int
    recommendations: List[Dict[str, Any]] = field(default_factory=list)
    ai_agent_used: Optional[str] = None
    raw_stocks: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'profile_id': self.profile_id,
            'profile_name': self.profile_name,
            'theme': self.theme,
            'run_type': self.run_type,
            'timestamp': self.timestamp,
            'stocks_found': self.stocks_found,
            'recommendations': self.recommendations,
            'ai_agent_used': self.ai_agent_used,
        }


class MultiScreener:
    """
    Multi-profile screener that runs multiple profiles concurrently
    and merges results with deduplication and priority handling.
    """

    def __init__(self, profile_manager: Optional[ProfileManager] = None,
                 api_key: Optional[str] = None):
        """
        Initialize MultiScreener

        Args:
            profile_manager: ProfileManager instance
            api_key: Polygon.io API key for data enrichment
        """
        self.profile_manager = profile_manager or ProfileManager()
        self.api_key = api_key or os.getenv('MASSIVE_API_KEY', '')

        # Import dependencies lazily to avoid circular imports
        self._finviz_client = None
        self._agent_manager = None

    def _get_finviz_client(self):
        """Get centralized FinvizClient with rate limiting"""
        if self._finviz_client is None:
            try:
                self._finviz_client = get_finviz_client()
                logger.info("[MULTI] Using centralized FinvizClient with rate limiting")
            except Exception as e:
                logger.warning(f"[MULTI] finviz_client not available: {e}")
                self._finviz_client = None
        return self._finviz_client

    def _get_finviz_scraper(self, url: str):
        """Get FinvizScraper instance (legacy wrapper for compatibility)"""
        try:
            from falcon_screener.ai_stock_screener import FinvizScraper
            return FinvizScraper(url)
        except ImportError:
            logger.warning("Could not import FinvizScraper, using basic scraper")
            from falcon_screener.daily_report import FinvizScreener
            return FinvizScreener  # Fallback to basic scraper

    def _get_agent_manager(self):
        """Get AIAgentManager instance lazily"""
        if self._agent_manager is None:
            try:
                from falcon_screener.ai_stock_screener import (
                    AIAgentManager, build_agents_from_env)
                agents = build_agents_from_env()
                if agents:
                    self._agent_manager = AIAgentManager(agents)
                else:
                    logger.warning(
                        "[MULTI] No AI API key configured (CLAUDE_API_KEY, "
                        "OPENAI_API_KEY, PERPLEXITY_API_KEY); "
                        "using score-based recommendations")
            except Exception as e:
                logger.warning(f"Could not initialize AIAgentManager: {e}")
                self._agent_manager = None

        return self._agent_manager

    def _enrich_trapped_shorts(self, stocks: List[Dict]) -> List[Dict]:
        """
        Run ThirdDayPatternDetector on stocks and inject pattern scores.
        Filters out stocks that don't match the 3-day pattern.
        """
        try:
            from falcon_screener.third_day_pattern import ThirdDayPatternDetector
        except ImportError:
            logger.error("[MULTI] Could not import ThirdDayPatternDetector")
            return stocks

        symbols = [s.get('ticker', s.get('symbol', '')) for s in stocks if s.get('ticker') or s.get('symbol')]
        if not symbols:
            return stocks

        # Extract average volumes from Finviz data
        avg_volumes = {}
        for s in stocks:
            ticker = s.get('ticker', s.get('symbol', ''))
            avg_vol = s.get('avg_volume', s.get('avgvol', 0))
            if isinstance(avg_vol, str):
                try:
                    avg_vol = float(avg_vol.replace(',', '').replace('K', 'e3').replace('M', 'e6'))
                except ValueError:
                    avg_vol = 0
            avg_volumes[ticker] = float(avg_vol)

        detector = ThirdDayPatternDetector()
        matches = detector.scan(symbols, avg_volumes)

        # Build lookup of pattern matches
        match_map = {m.symbol: m for m in matches}

        # Inject pattern data into stock dicts, filter to matches only
        enriched = []
        for s in stocks:
            ticker = s.get('ticker', s.get('symbol', ''))
            match = match_map.get(ticker)
            if not match:
                continue

            s['pattern_score'] = match.score
            s['day1_body_pct'] = match.day1_body_pct
            s['day1_rvol'] = match.day1_rvol
            s['harami_quality'] = match.harami_quality
            s['day3_trigger'] = match.day3_trigger
            s['day1_high'] = match.day1_high
            s['day2_high'] = match.day2_high
            s['day2_low'] = match.day2_low
            enriched.append(s)

        logger.info(f"[MULTI] Trapped shorts pattern: {len(enriched)}/{len(stocks)} stocks matched")
        return enriched

    def run_profile(self, profile: ScreenerProfile, run_type: str,
                    use_ai: bool = True) -> ScreenResult:
        """
        Run a single screener profile

        Args:
            profile: ScreenerProfile to run
            run_type: 'morning', 'midday', or 'evening'
            use_ai: Whether to use AI for analysis (can be disabled for testing)

        Returns:
            ScreenResult with stocks and recommendations
        """
        import pytz
        est = pytz.timezone('US/Eastern')
        timestamp = datetime.datetime.now(est).isoformat()

        logger.info(f"[MULTI] Running profile: {profile.name} ({run_type})")

        # Extract filters from profile URL
        finviz_url = profile.finviz_url or profile.build_finviz_url()
        logger.info(f"[MULTI] Finviz URL: {finviz_url}")

        # Extract filters from URL
        import urllib.parse
        parsed = urllib.parse.urlparse(finviz_url)
        params = urllib.parse.parse_qs(parsed.query)
        filters = params.get('f', [''])[0]

        # Fetch stocks from Finviz using rate-limited client
        stocks = []
        try:
            client = self._get_finviz_client()

            # Try Elite API first if auth key is configured
            if client and client.auth_key:
                # Include earnings data for earnings-themed profiles
                include_earnings = (profile.theme == 'earnings')
                stocks = client.get_stocks(filters=filters, limit=30, include_earnings=include_earnings)
                logger.info(f"[MULTI] Found {len(stocks)} stocks (Elite API)")

            # Fallback to free Finviz web scraping if Elite unavailable or returned 0
            if not stocks:
                logger.info("[MULTI] Falling back to free Finviz web scraping")
                try:
                    from falcon_screener.daily_report import FinvizScreener
                    # Use top gainers as a fallback (rate-limited)
                    stocks = FinvizScreener.get_top_gainers_today(30)
                    logger.info(f"[MULTI] Found {len(stocks)} stocks (free Finviz scraping)")
                except Exception as e:
                    logger.warning(f"[MULTI] Free Finviz scraping failed: {e}")
                    # Try legacy scraper as last resort
                    scraper = self._get_finviz_scraper(finviz_url)
                    if hasattr(scraper, 'get_stocks'):
                        stocks = scraper.get_stocks(limit=30)
                    elif hasattr(scraper, 'get_top_gainers_today'):
                        stocks = scraper.get_top_gainers_today(30)
                    logger.info(f"[MULTI] Found {len(stocks)} stocks (legacy scraper)")
        except Exception as e:
            logger.error(f"[MULTI] Failed to fetch stocks: {e}")
            stocks = []

        # Filter by sector focus if specified
        if profile.sector_focus:
            stocks = [
                s for s in stocks
                if s.get('sector', '') in profile.sector_focus
            ]
            logger.info(f"[MULTI] After sector filter: {len(stocks)} stocks")

        # Theme-specific enrichment: Trapped Shorts pattern detection
        if profile.theme == 'trapped_shorts' and stocks:
            stocks = self._enrich_trapped_shorts(stocks)

        # Apply profile weights to score stocks
        weighted_stocks = self._apply_weights(stocks, profile.weights)

        # Sort by weighted score
        weighted_stocks.sort(key=lambda x: x.get('_weighted_score', 0), reverse=True)

        # AI Analysis (if enabled and agent manager available)
        recommendations = []
        ai_agent_used = None

        if use_ai and weighted_stocks:
            agent_manager = self._get_agent_manager()
            if agent_manager:
                try:
                    recommendations, ai_agent_used = self._analyze_with_ai(
                        weighted_stocks[:20],  # Top 20 for AI analysis
                        profile,
                        run_type
                    )
                except Exception as e:
                    logger.error(f"[MULTI] AI analysis failed: {e}")
            else:
                # Create basic recommendations without AI
                recommendations = self._create_basic_recommendations(
                    weighted_stocks[:10], profile
                )
        elif weighted_stocks:
            # AI disabled - create basic recommendations from weighted scores
            recommendations = self._create_basic_recommendations(
                weighted_stocks[:10], profile
            )

        # Carry the screened row's own facts onto each recommendation. The AI
        # path returns only what the model wrote, so sector and market cap were
        # lost and the trader could not classify a name at all -- every symbol
        # routed to the default strategy (falcon-trader#46).
        recommendations = self._attach_screened_facts(recommendations, weighted_stocks)

        # Create result
        result = ScreenResult(
            profile_id=profile.id or 0,
            profile_name=profile.name,
            theme=profile.theme,
            run_type=run_type,
            timestamp=timestamp,
            stocks_found=len(stocks),
            recommendations=recommendations,
            ai_agent_used=ai_agent_used,
            raw_stocks=weighted_stocks[:20],
        )

        # Log the run to database
        if profile.id:
            self.profile_manager.log_profile_run(
                profile_id=profile.id,
                run_type=run_type,
                stocks_found=len(stocks),
                recommendations=len(recommendations),
                ai_agent=ai_agent_used or 'none',
                run_data=result.to_dict()
            )

        return result

    def _apply_weights(self, stocks: List[Dict], weights: Dict[str, float]) -> List[Dict]:
        """
        Apply profile weights to score stocks

        Args:
            stocks: List of stock dictionaries
            weights: Weight dictionary (factor_name -> weight)

        Returns:
            Stocks with _weighted_score added
        """
        if not weights:
            # Default scoring by performance
            for stock in stocks:
                stock['_weighted_score'] = abs(stock.get('change_pct', stock.get('change', 0)))
            return stocks

        for stock in stocks:
            score = 0.0

            # Performance-based weights
            if 'performance_5min' in weights:
                perf_5min = stock.get('perf_5min', stock.get('performance_5min', 0))
                if isinstance(perf_5min, str):
                    try:
                        perf_5min = float(perf_5min.replace('%', ''))
                    except ValueError:
                        perf_5min = 0
                score += abs(perf_5min) * weights['performance_5min']

            # Volume-based weights
            if 'relative_volume' in weights:
                rvol = stock.get('relative_volume', stock.get('rvol', 1.0))
                if isinstance(rvol, str):
                    try:
                        rvol = float(rvol)
                    except ValueError:
                        rvol = 1.0
                score += min(rvol / 2, 5) * weights['relative_volume']  # Cap at 5

            # RSI weights (favor oversold for mean reversion)
            if 'rsi_oversold' in weights:
                rsi = stock.get('rsi', 50)
                if isinstance(rsi, str):
                    try:
                        rsi = float(rsi)
                    except ValueError:
                        rsi = 50
                if rsi < 40:
                    score += (40 - rsi) / 40 * weights['rsi_oversold']

            # Sector match
            if 'sector_match' in weights:
                score += weights['sector_match']  # Already filtered by sector

            # Trapped Shorts pattern weights
            if 'day1_momentum' in weights:
                body_pct = stock.get('day1_body_pct', 0)
                # Normalize: 3% = baseline, 8%+ = perfect
                score += min(body_pct / 8.0, 1.0) * weights['day1_momentum']

            if 'day1_volume' in weights:
                rvol = stock.get('day1_rvol', 0)
                # Normalize: 1.5x = baseline, 3x+ = perfect
                score += min(rvol / 3.0, 1.0) * weights['day1_volume']

            if 'harami_quality' in weights:
                hq = stock.get('harami_quality', 0)
                score += hq * weights['harami_quality']

            if 'day3_trigger' in weights:
                triggered = stock.get('day3_trigger', False)
                score += (1.0 if triggered else 0.3) * weights['day3_trigger']

            # Change percentage
            change = stock.get('change_pct', stock.get('change', 0))
            if isinstance(change, str):
                try:
                    change = float(change.replace('%', ''))
                except ValueError:
                    change = 0
            score += abs(change) * 0.1  # Small bonus for movement

            stock['_weighted_score'] = round(score, 4)

        return stocks

    #: Facts the trader needs that only the screener's own data has. Price and
    #: average volume are included because they date the recommendation: the
    #: trader re-fetches a live price, and a large gap says the screen is old.
    #: market_cap is Finviz's raw cell, which is in *millions*; market_cap_usd
    #: is the same figure in dollars. Both are carried: the raw one is what a
    #: human reads, the _usd one is what the trader classifies on, and naming
    #: the unit is why it stopped being guessed (falcon-core#41).
    #: earnings_date is only present for earnings-themed profiles; without it
    #: an AI-written earnings play reports "Earnings: N/A".
    CARRIED_FIELDS = ('sector', 'industry', 'market_cap', 'market_cap_usd',
                      'price', 'avg_volume', 'earnings_date')

    def _attach_screened_facts(self, recommendations: List[Dict],
                               stocks: List[Dict]) -> List[Dict]:
        """Copy sector, capitalisation and the screened price onto each rec.

        Never overwrites a field the recommendation already carries, and a name
        the screen does not contain is left alone rather than invented.
        """
        by_ticker = {}
        for stock in stocks or []:
            ticker = str(stock.get('ticker') or stock.get('symbol') or '').strip().upper()
            if ticker:
                by_ticker.setdefault(ticker, stock)

        for rec in recommendations or []:
            if not isinstance(rec, dict):
                continue
            ticker = str(rec.get('ticker') or rec.get('symbol') or '').strip().upper()
            stock = by_ticker.get(ticker)
            if not stock:
                continue
            for field in self.CARRIED_FIELDS:
                value = stock.get(field)
                if value in (None, '') or rec.get(field) not in (None, ''):
                    continue
                rec[field] = value
            rec.setdefault('screened_price', stock.get('price'))
            # The screen calls it target_price; recommendations call it
            # analyst_target (see _create_basic_recommendations).
            if stock.get('target_price') not in (None, '') \
                    and rec.get('analyst_target') in (None, ''):
                rec['analyst_target'] = stock.get('target_price')

        return recommendations or []

    def _analyze_with_ai(self, stocks: List[Dict], profile: ScreenerProfile,
                         run_type: str) -> tuple:
        """
        Analyze stocks with AI agent

        Args:
            stocks: List of stocks to analyze
            profile: Profile configuration
            run_type: Type of run

        Returns:
            Tuple of (recommendations, agent_used)
        """
        agent_manager = self._get_agent_manager()
        if not agent_manager:
            return [], None

        # Build prompt based on profile theme
        prompt = self._build_analysis_prompt(stocks, profile, run_type)

        # Query AI
        response = agent_manager.query(prompt)

        if not response:
            return [], None

        # Parse response
        recommendations = self._parse_ai_response(response, profile)
        last_used = getattr(agent_manager, 'last_used', None)
        agent_used = last_used.value if last_used else None

        return recommendations, agent_used

    def _build_analysis_prompt(self, stocks: List[Dict], profile: ScreenerProfile,
                               run_type: str) -> str:
        """Build AI analysis prompt based on profile theme"""

        # Format stock list with theme-specific fields
        stock_lines = []
        for s in stocks[:15]:
            ticker = s.get('ticker', s.get('symbol', 'N/A'))
            price = s.get('price', 0)
            change = s.get('change_pct', s.get('change', 0))
            # The Finviz client names it rel_volume; the older names are kept
            # for rows from other sources. A missing value must read as
            # unknown, not as a relative volume of zero.
            rvol = next((s.get(k) for k in ('rel_volume', 'relative_volume', 'rvol')
                         if s.get(k) not in (None, '')), None)
            sector = s.get('sector', 'N/A')

            rvol_text = f"{rvol}x" if rvol is not None else "N/A"
            line = f"- {ticker}: ${price:.2f}, Change: {change}%, RVOL: {rvol_text}, Sector: {sector}"

            # Without the report date the model reads any move in an earnings
            # screen as the reaction, including for names yet to report.
            if s.get('earnings_date'):
                line += f", Earnings: {s.get('earnings_date')}"
            if s.get('target_price') not in (None, ''):
                line += f", Analyst target: ${s.get('target_price')}"

            # Append trapped shorts pattern data if present
            if s.get('harami_quality') is not None:
                hq = s.get('harami_quality', 0)
                d1_body = s.get('day1_body_pct', 0)
                d2_high = s.get('day2_high', 0)
                d1_high = s.get('day1_high', 0)
                d2_low = s.get('day2_low', 0)
                triggered = "YES" if s.get('day3_trigger') else "NO"
                line += (f" | Harami: {hq:.0%}, Day1 Body: {d1_body:.1f}%, "
                         f"Trigger(>{d2_high:.2f}): {triggered}, "
                         f"Target: ${d1_high:.2f}, Stop: ${d2_low:.2f}")

            stock_lines.append(line)

        stock_list = "\n".join(stock_lines)

        theme_context = {
            'momentum': "Focus on breakout potential, volume confirmation, and momentum continuation.",
            'earnings': (
                "Focus on earnings reaction potential, historical surprise patterns, and implied volatility.\n"
                "Each stock's Earnings field is its report date and time in US Eastern time "
                "(around 8:30 AM means before the open, 4:30 PM means after the close). "
                "Compare it with the current time above: if the report is still ahead, the company "
                "has NOT reported yet, so treat today's move as positioning ahead of earnings, "
                "never as a reaction to them, and say which case applies."
            ),
            'seasonal': "Focus on sector rotation patterns, seasonal trends, and institutional flow.",
            'trapped_shorts': (
                "These stocks show a 3rd Day Setup (Trapped Shorts) pattern:\n"
                "- Day 1: Large bullish momentum candle with high volume\n"
                "- Day 2: Bearish harami candle (shorts entered here)\n"
                "- Day 3: Price crossing above Day 2's high traps those shorts\n\n"
                "Focus your analysis on:\n"
                "- Entry: Buy on confirmed break above Day 2 high\n"
                "- Target: Day 1 high (trapped shorts covering drives price there)\n"
                "- Stop loss: Below Day 2 low\n"
                "- Risk/reward ratio based on these specific levels\n"
                "- Whether the Day 3 trigger has already fired or is pending"
            ),
        }

        time_context = {
            'morning': "Pre-market analysis for day trading opportunities.",
            'midday': "Intraday momentum evaluation for afternoon trades.",
            'evening': "End-of-day review for overnight/swing trade setups.",
        }

        now_et = datetime.datetime.now(pytz.timezone("America/New_York"))

        return f"""
Current time: {now_et:%A %m/%d/%Y %I:%M %p} US Eastern.

Analyze these stocks for {profile.name} ({profile.theme} theme):

{stock_list}

{theme_context.get(profile.theme, '')}
{time_context.get(run_type, '')}

The trader buys shares only: long equity positions, no short selling and no options.
Recommend only stocks worth buying. If a setup is bearish, leave it out rather than
suggesting a short, puts or any other way to trade the downside. Entry, target and
stop loss are for a long position, so the target is above the entry and the stop below it.

For each promising stock, provide:
1. Ticker symbol
2. Entry price range, as two plain numbers joined by a hyphen, e.g. 20.40-20.85
3. Target price, as a plain number, e.g. 23.00
4. Stop loss, as a plain number, e.g. 19.30
   (no currency symbols, spaces or words in any of the three price fields)
5. Brief reasoning (1-2 sentences)
6. Risk level (High/Medium/Low)
7. Confidence score (1-10)

Return up to 5 recommendations in JSON format (fewer if fewer are worth buying):
[{{"ticker": "...", "entry_price_range": "...", "target_price": "...", "stop_loss": "...", "reasoning": "...", "risk_level": "...", "confidence_score": N}}]
"""

    #: Price fields the model writes as text. One model run returned
    #: "20.40-20.85" and the next "$179.50 - $182.00"; they are normalised to
    #: the first form so a reader has a single format to handle.
    PRICE_FIELDS = ('entry_price_range', 'target_price', 'stop_loss')

    @staticmethod
    def _plain_price(value):
        """'$179.50 - $182.00' -> '179.50-182.00'; '$1,195.00' -> '1195.00'.

        Anything that is not a price or a range of two is returned unchanged
        rather than guessed at.
        """
        if not isinstance(value, str):
            return value
        import re
        cleaned = value.replace('$', '').replace(',', '').strip()
        cleaned = re.sub(r'\s*(?:-|–|—|to)\s*', '-', cleaned)
        if re.fullmatch(r'\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?', cleaned):
            return cleaned
        return value

    def _parse_ai_response(self, response: str,
                           profile: ScreenerProfile) -> List[Dict]:
        """Parse AI response into recommendations"""
        try:
            # Try to extract JSON from response
            import re

            # Look for JSON array
            json_match = re.search(r'\[[\s\S]*\]', response)
            if json_match:
                recommendations = json.loads(json_match.group())

                # Add profile source
                for rec in recommendations:
                    rec['profile_source'] = profile.name
                    rec['theme'] = profile.theme
                    for price_field in self.PRICE_FIELDS:
                        if price_field in rec:
                            rec[price_field] = self._plain_price(rec[price_field])

                return recommendations
        except (json.JSONDecodeError, Exception) as e:
            logger.warning(f"[MULTI] Failed to parse AI response: {e}")

        return []

    def _create_basic_recommendations(self, stocks: List[Dict],
                                      profile: ScreenerProfile) -> List[Dict]:
        """Create basic recommendations without AI"""
        recommendations = []

        for stock in stocks[:5]:
            ticker = stock.get('ticker', stock.get('symbol', ''))
            price = stock.get('price', 0)

            if not ticker or not price:
                continue

            rec = {
                'ticker': ticker,
                'company': stock.get('company', ''),
                'sector': stock.get('sector', ''),
                'entry_price_range': f"{price*0.98:.2f}-{price*1.02:.2f}",
                'target_price': f"{price*1.08:.2f}",
                'stop_loss': f"{price*0.95:.2f}",
                'reasoning': f"High weighted score ({stock.get('_weighted_score', 0):.2f}) based on {profile.theme} criteria",
                'risk_level': 'High' if price < 5 else 'Medium',
                'confidence_score': 5,
                'profile_source': profile.name,
                'theme': profile.theme,
            }

            # Add earnings date for earnings-themed profiles
            if profile.theme == 'earnings' and stock.get('earnings_date'):
                rec['earnings_date'] = stock.get('earnings_date')
                rec['reasoning'] = f"Earnings: {stock.get('earnings_date')} | Score: {stock.get('_weighted_score', 0):.2f}"

            # Add target price if available
            if stock.get('target_price'):
                rec['analyst_target'] = stock.get('target_price')

            recommendations.append(rec)

        return recommendations

    def run_scheduled_profiles(self, run_type: str,
                               use_ai: bool = True) -> List[ScreenResult]:
        """
        Run all profiles scheduled for this time

        Args:
            run_type: 'morning', 'midday', or 'evening'
            use_ai: Whether to use AI analysis

        Returns:
            List of ScreenResults from all profiles
        """
        profiles = self.profile_manager.get_active_profiles_for_schedule(run_type)

        logger.info(f"[MULTI] Running {len(profiles)} profiles for {run_type} schedule")

        results = []
        for profile in profiles:
            try:
                result = self.run_profile(profile, run_type, use_ai)
                results.append(result)
            except Exception as e:
                logger.error(f"[MULTI] Failed to run profile {profile.name}: {e}")

        return results

    def merge_results(self, results: List[ScreenResult],
                      dedup: bool = True) -> List[Dict]:
        """
        Merge results from multiple profiles

        Args:
            results: List of ScreenResults
            dedup: Remove duplicate tickers (keep highest confidence)

        Returns:
            Merged and deduplicated recommendations
        """
        all_recommendations = []

        for result in results:
            for rec in result.recommendations:
                rec['_source_profile'] = result.profile_name
                rec['_source_theme'] = result.theme
                rec['_run_timestamp'] = result.timestamp
                all_recommendations.append(rec)

        if not dedup:
            return all_recommendations

        # Deduplicate by ticker, keeping highest confidence
        ticker_map = {}
        for rec in all_recommendations:
            ticker = rec.get('ticker', '')
            if not ticker:
                continue

            existing = ticker_map.get(ticker)
            if not existing:
                ticker_map[ticker] = rec
            else:
                # Keep higher confidence
                if rec.get('confidence_score', 0) > existing.get('confidence_score', 0):
                    ticker_map[ticker] = rec

        merged = list(ticker_map.values())

        # Sort by confidence
        merged.sort(key=lambda x: x.get('confidence_score', 0), reverse=True)

        logger.info(f"[MULTI] Merged {len(all_recommendations)} -> {len(merged)} recommendations")

        return merged

    def save_results(self, results: List[ScreenResult], merged: List[Dict],
                     output_file: str = 'screened_stocks.json') -> str:
        """
        Save screening results to JSON file

        Args:
            results: Individual profile results
            merged: Merged recommendations
            output_file: Output filename

        Returns:
            Path to saved file
        """
        import pytz
        est = pytz.timezone('US/Eastern')
        timestamp = datetime.datetime.now(est)

        # Build output structure matching existing format
        output = {
            'timestamp': timestamp.isoformat(),
            'screen_type': results[0].run_type if results else 'unknown',
            'total_stocks': sum(r.stocks_found for r in results),
            'profiles_run': [r.to_dict() for r in results],
            'recommendations': merged,
        }

        # Write to shared data directory (/var/lib/falcon in containers, CWD otherwise)
        data_dir = os.environ.get('FALCON_DATA_DIR', '/var/lib/falcon')
        if not os.path.isdir(data_dir):
            data_dir = os.getcwd()
        output_path = os.path.join(data_dir, output_file)

        existing_data = []
        if os.path.exists(output_path):
            try:
                with open(output_path, 'r') as f:
                    existing_data = json.load(f)
                    if not isinstance(existing_data, list):
                        existing_data = [existing_data]
            except (json.JSONDecodeError, Exception):
                existing_data = []

        # Append new results
        existing_data.append(output)

        # Keep only last 30 days
        cutoff = (timestamp - datetime.timedelta(days=30)).isoformat()
        existing_data = [
            e for e in existing_data
            if e.get('timestamp', '') >= cutoff
        ]

        # Save
        with open(output_path, 'w') as f:
            json.dump(existing_data, f, indent=2)

        logger.info(f"[MULTI] Saved results to {output_path}")

        return output_path


def main():
    """CLI entry point for falcon-screener"""
    import argparse

    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    parser = argparse.ArgumentParser(description='Multi-Profile Screener')
    parser.add_argument('--run-type', choices=['morning', 'midday', 'evening'],
                        default='morning', help='Schedule time to run')
    parser.add_argument('--no-ai', action='store_true', help='Disable AI analysis')
    parser.add_argument('--profile', type=str, help='Run specific profile by name')
    parser.add_argument('--init', action='store_true', help='Initialize default profiles')

    args = parser.parse_args()

    # Initialize
    db = get_db_manager()
    db.init_schema()

    profile_manager = ProfileManager(db)
    screener = MultiScreener(profile_manager)

    if args.init:
        from falcon_screener.profile_templates import initialize_default_profiles
        initialize_default_profiles(profile_manager)
        print("\nDefault profiles initialized.")
        sys.exit(0)

    if args.profile:
        # Run specific profile
        profile = profile_manager.get_profile_by_name(args.profile)
        if not profile:
            print(f"Profile not found: {args.profile}")
            sys.exit(1)

        result = screener.run_profile(profile, args.run_type, not args.no_ai)
        print(f"\nProfile: {result.profile_name}")
        print(f"Stocks found: {result.stocks_found}")
        print(f"Recommendations: {len(result.recommendations)}")

        for rec in result.recommendations:
            print(f"  - {rec['ticker']}: {rec.get('reasoning', '')[:50]}...")
    else:
        # Run scheduled profiles
        results = screener.run_scheduled_profiles(args.run_type, not args.no_ai)

        if results:
            merged = screener.merge_results(results)
            output_path = screener.save_results(results, merged)

            print(f"\n{'='*70}")
            print(f"MULTI-SCREENER RESULTS - {args.run_type.upper()}")
            print(f"{'='*70}")
            print(f"Profiles run: {len(results)}")
            print(f"Total recommendations: {len(merged)}")

            # Show earnings plays separately with dates
            earnings_recs = [r for r in merged if r.get('theme') == 'earnings']
            if earnings_recs:
                print(f"\n--- EARNINGS PLAYS ({len(earnings_recs)}) ---")
                for rec in earnings_recs:
                    earnings_dt = rec.get('earnings_date', 'N/A')
                    target = rec.get('analyst_target', '')
                    target_str = f" | Target: ${target:.2f}" if target else ""
                    print(f"  {rec['ticker']:6s} Earnings: {earnings_dt}{target_str}")

            print(f"\nOutput saved to: {output_path}")

            print(f"\nTop recommendations:")
            for rec in merged[:10]:
                print(f"  [{rec.get('_source_profile', 'unknown')}] "
                      f"{rec['ticker']}: {rec.get('reasoning', '')[:40]}...")
        else:
            print(f"No profiles scheduled for {args.run_type}")


if __name__ == '__main__':
    main()
