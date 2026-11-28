Fast Sxxt price scanner.

Instead of loading the results web page for every date, it opens sxxt web page once
in a headless browser and then calls the same JSON API the page uses
(BookingService/GetOfferRecommendationsV2) for every pickup date/duration,
two at a time. ~550 searches (3 months x 6 durations) take about 4-6 minutes.

Requires python.
Setup:   pip install playwright && playwright install chromium
Run:     python sxxt_search.py                # one pass
         python sxxt_search.py --every 6h     # repeat
