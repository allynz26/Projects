# Pure Storage Python SDKs Sample Scripts

This repositoy contains a collection of sample Python scripts leveraging the following Pure Storage Python SDKs:
- [Pure Storage FlashArray REST 1.x Python SDK](https://pypi.org/project/purestorage)
- [Pure Storage FlashBlade REST 1.x Python SDK](https://pypi.org/project/purity-fb)
- [Pure Storage Unified Python SDK](https://pypi.org/project/py-pure-client)

## Latency dashboard

[latency-dashboard/](latency-dashboard/) is a self-updating latency dashboard for FlashArray fleets: a fleet heat map against each array's own baseline, night-over-night patterns, spike breakdowns with likely causes, and host path redundancy for every array in one grid. One file, standard library only (it calls the REST 2.x API directly, no SDK needed), read-only. Runs from cron, as a morning email or as a live page. See its README.

