# Fraport Maintenance Intelligence

Fraport wants to automate maintenance dispatch. Its [DF94 call](https://www.fraport.com/en/our-group/digitalization.html) closes **December 11, 2026**.

I built a working prototype from the public brief. It reconciles SAP-PM and CRM records around the same equipment, then computes a dispatch queue and flags cases for review. This is a concrete example of [Netter’s operational data model](https://www.netter.ai/en/) applied to maintenance.

![A computed dispatch queue and the source evidence linking an SAP order and a CRM report to the same door. Synthetic data.](presales/dispatch-queue.png)

[Watch the 57-second demo](presales/Fraport-Maintenance-Intelligence.mp4?raw=1)

```sh
python -B ops_app.py
```

Python 3.11+. In the browser, select **Load sample sources**, then **Run dispatch**.

Independent prototype with synthetic data. Decisions are recorded locally. [Source code](ops_engine.py) · [Sample exports and equipment directory](data/)
