# Project documentation

## Overview

WebsitePinger is a small Python utility whose entry point is `main.py`. It reads monitored sites from `websites.json` and declares its dependencies in `requirements.txt`.

## Development

Create a virtual environment, install dependencies, review the JSON configuration, and run:

```bash
python main.py
```

Confirm the expected URL schema and output behavior in the source before scheduling it.

## Operational guidance

Use reasonable request timeouts, retries with backoff, a descriptive user agent, and rate limits. Do not use the tool to probe systems without authorization, and avoid storing unnecessary response bodies.
