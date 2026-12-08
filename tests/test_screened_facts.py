"""Sector and capitalisation carried from the screen onto each recommendation.

The AI path returns only what the model wrote, so sector and market cap were
dropped. The trader then had nothing to classify a name with, and every symbol
routed to the default strategy (falcon-trader#46).
"""

import pytest

from falcon_screener.multi_screener import MultiScreener


def _attach(recs, stocks):
    screener = MultiScreener.__new__(MultiScreener)   # no DB, no API keys
    return screener._attach_screened_facts(recs, stocks)


STOCK = {"ticker": "NKE", "sector": "Consumer Cyclical", "industry": "Footwear",
         "market_cap": "48.50B", "price": 33.87, "avg_volume": 27824210.0}


def test_sector_and_capitalisation_are_carried():
    recs = _attach([{"ticker": "NKE", "confidence_score": 7}], [STOCK])
    assert recs[0]["sector"] == "Consumer Cyclical"
    assert recs[0]["market_cap"] == "48.50B"
    assert recs[0]["avg_volume"] == 27824210.0


def test_the_screened_price_is_recorded_separately():
    """The trader re-fetches a live price; this dates the recommendation."""
    recs = _attach([{"ticker": "NKE"}], [STOCK])
    assert recs[0]["screened_price"] == 33.87


def test_matching_is_case_insensitive():
    assert _attach([{"ticker": "nke"}], [STOCK])[0]["sector"] == "Consumer Cyclical"


def test_symbol_is_accepted_in_place_of_ticker():
    assert _attach([{"symbol": "NKE"}], [STOCK])[0]["sector"] == "Consumer Cyclical"


def test_a_value_the_model_already_supplied_is_not_overwritten():
    recs = _attach([{"ticker": "NKE", "sector": "Model Said This"}], [STOCK])
    assert recs[0]["sector"] == "Model Said This"


def test_a_name_absent_from_the_screen_is_left_alone():
    """The model occasionally names something that was not screened."""
    assert "sector" not in _attach([{"ticker": "TSLA"}], [STOCK])[0]


def test_empty_values_in_the_screen_are_not_copied():
    recs = _attach([{"ticker": "NKE"}], [{"ticker": "NKE", "sector": "", "market_cap": None}])
    assert "sector" not in recs[0] and "market_cap" not in recs[0]


@pytest.mark.parametrize("recs", [None, []])
def test_no_recommendations_is_an_empty_list(recs):
    assert _attach(recs, [STOCK]) == []


@pytest.mark.parametrize("stocks", [None, []])
def test_no_screened_rows_leaves_recommendations_untouched(stocks):
    assert _attach([{"ticker": "NKE"}], stocks) == [{"ticker": "NKE"}]


def test_non_dict_entries_do_not_raise():
    assert _attach(["junk", {"ticker": "NKE"}], [STOCK])[1]["sector"] == "Consumer Cyclical"


def test_the_first_row_for_a_ticker_wins():
    duplicate = dict(STOCK, sector="Second Row")
    assert _attach([{"ticker": "NKE"}], [STOCK, duplicate])[0]["sector"] == "Consumer Cyclical"


def test_carried_fields_are_the_ones_the_trader_needs():
    assert set(MultiScreener.CARRIED_FIELDS) >= {"sector", "market_cap"}


def test_market_cap_in_dollars_is_carried_alongside_the_raw_cell():
    """Finviz's cell is in millions; the trader classifies on the dollars."""
    stock = dict(STOCK, market_cap="48500.00", market_cap_usd=4.85e10)
    recs = _attach([{"ticker": "NKE"}], [stock])
    assert recs[0]["market_cap"] == "48500.00"
    assert recs[0]["market_cap_usd"] == 4.85e10


def test_the_dollar_field_is_in_the_carried_set():
    assert "market_cap_usd" in MultiScreener.CARRIED_FIELDS


EARNINGS_STOCK = dict(STOCK, earnings_date="12/10/2026 4:30:00 PM", target_price=41.5)


def test_earnings_date_is_carried_onto_an_ai_recommendation():
    """The AI path dropped it, so earnings plays printed 'Earnings: N/A'."""
    recs = _attach([{"ticker": "NKE"}], [EARNINGS_STOCK])
    assert recs[0]["earnings_date"] == "12/10/2026 4:30:00 PM"


def test_target_price_is_carried_as_analyst_target():
    recs = _attach([{"ticker": "NKE"}], [EARNINGS_STOCK])
    assert recs[0]["analyst_target"] == 41.5


def test_an_analyst_target_the_model_supplied_is_kept():
    recs = _attach([{"ticker": "NKE", "analyst_target": 50}], [EARNINGS_STOCK])
    assert recs[0]["analyst_target"] == 50


def test_a_screen_without_earnings_columns_adds_neither():
    recs = _attach([{"ticker": "NKE"}], [STOCK])
    assert "earnings_date" not in recs[0] and "analyst_target" not in recs[0]


# --- What the model is told -------------------------------------------------

from types import SimpleNamespace


def _prompt(stocks, theme="earnings"):
    screener = MultiScreener.__new__(MultiScreener)
    profile = SimpleNamespace(name="Earnings Plays", theme=theme)
    return screener._build_analysis_prompt(stocks, profile, "evening")


def test_the_prompt_gives_the_model_each_earnings_date():
    """Without it the model called a pre-earnings move an earnings reaction."""
    prompt = _prompt([dict(EARNINGS_STOCK, change_pct=6.5)])
    assert "Earnings: 12/10/2026 4:30:00 PM" in prompt
    assert "Analyst target: $41.5" in prompt


def test_the_prompt_states_the_current_eastern_time():
    assert "US Eastern" in _prompt([EARNINGS_STOCK]).splitlines()[1]


def test_the_earnings_theme_tells_the_model_to_check_before_or_after():
    assert "NOT reported yet" in _prompt([EARNINGS_STOCK])


def test_a_stock_without_an_earnings_date_gets_no_earnings_field():
    line = [l for l in _prompt([STOCK], theme="momentum").splitlines() if l.startswith("- NKE")][0]
    assert "Earnings:" not in line and "Analyst target" not in line


def test_the_prompt_says_the_trader_is_long_only():
    """The model suggested puts on a name the trader could only have bought."""
    for theme in ("earnings", "momentum", "seasonal"):
        prompt = _prompt([STOCK], theme=theme)
        assert "long equity positions" in prompt
        assert "no short selling and no options" in prompt


def test_the_prompt_allows_fewer_than_five_picks():
    assert "up to 5 recommendations" in _prompt([STOCK])


# --- Relative volume and price format ---------------------------------------

def _line(stock, theme="seasonal"):
    return [l for l in _prompt([stock], theme=theme).splitlines() if l.startswith("- NKE")][0]


def test_relative_volume_is_read_from_the_finviz_field_name():
    """The client calls it rel_volume; the prompt looked for two other names."""
    assert "RVOL: 2.4x" in _line(dict(STOCK, rel_volume=2.4))


def test_older_relative_volume_names_still_work():
    assert "RVOL: 1.7x" in _line(dict(STOCK, relative_volume=1.7))
    assert "RVOL: 3.1x" in _line(dict(STOCK, rvol=3.1))


def test_missing_relative_volume_reads_as_unknown():
    assert "RVOL: N/A" in _line(dict(STOCK, rel_volume=None))
    assert "N/Ax" not in _line(STOCK)


@pytest.mark.parametrize("raw, plain", [
    ("$179.50 - $182.00", "179.50-182.00"),
    ("20.40-20.85", "20.40-20.85"),
    ("$23.00", "23.00"),
    ("$1,195.00", "1195.00"),
    ("17.90 to 18.30", "17.90-18.30"),
    ("44.60 – 45.40", "44.60-45.40"),
])
def test_prices_are_normalised_to_one_format(raw, plain):
    assert MultiScreener._plain_price(raw) == plain


@pytest.mark.parametrize("value", ["market open", "above 20", "", None, 23.5])
def test_anything_that_is_not_a_price_is_left_alone(value):
    assert MultiScreener._plain_price(value) == value


def test_parsed_recommendations_have_plain_prices():
    screener = MultiScreener.__new__(MultiScreener)
    profile = SimpleNamespace(name="P", theme="seasonal")
    reply = '[{"ticker": "RGEN", "entry_price_range": "$179.50 - $182.00", "target_price": "$195.00", "stop_loss": "$172.50"}]'
    rec = screener._parse_ai_response(reply, profile)[0]
    assert (rec["entry_price_range"], rec["target_price"], rec["stop_loss"]) == ("179.50-182.00", "195.00", "172.50")
