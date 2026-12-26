"""Named stock lists for --symbols.

sp100_2016 approximates the S&P 100 as it stood in early 2016 (one share class per
company). It was written down from memory, not from an index file, so a few names may
be off. It deliberately keeps companies that later shrank, were bought or delisted:
testing on today's winners would make any strategy look good. Download it with
--asof 2016-01-04 so old tickers (FB, PCLN...) resolve to the right company.

Left out for data quality, not performance: UTX, DOW and DD, whose 2017-2020 mergers
and spin-offs show up as false price jumps in Alpaca's adjusted history."""

from datetime import date

UNIVERSES: dict[str, tuple[str, ...]] = {
    "sp100_2016": tuple("""
        AAPL ABBV ABT ACN AGN AIG ALL AMGN AMZN AXP BA BAC BIIB BK BLK BMY BRK.B C CAT CELG
        CL CMCSA COF COP COST CSCO CVS CVX DIS DUK EMC EMR EXC F FB FDX FOXA GD GE
        GILD GM GOOGL GS HAL HD HON IBM INTC JNJ JPM KMI KO LLY LMT LOW MA MCD MDLZ MDT MET
        MMM MO MON MRK MS MSFT NKE ORCL OXY PCLN PEP PFE PG PM PYPL QCOM RTN SBUX SLB SO SPG
        T TGT TWX TXN UNH UNP UPS USB V VZ WBA WFC WMT XOM""".split()),
}

# Final session of companies in these lists that were bought out. Some of their tickers
# were later reused by unrelated securities, so anything after this date is dropped.
LAST_SESSION: dict[str, dict[str, date]] = {
    "sp100_2016": {
        "EMC": date(2016, 9, 6), "MON": date(2018, 6, 6), "TWX": date(2018, 6, 14),
        "CELG": date(2019, 11, 20), "RTN": date(2020, 4, 2), "AGN": date(2020, 5, 8),
    },
}
