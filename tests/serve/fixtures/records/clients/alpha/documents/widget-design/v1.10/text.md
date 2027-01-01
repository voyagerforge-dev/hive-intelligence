---
id: alpha/doc/widget-design
type: document
version: v1.10
---

## 1 Purpose {#purpose}

This design describes how a widget moves down the paint line.

## 4 Queue table {#queue-table}

Each part has one queue.

Table t1 {#t1}

| row | Part | Queue name | Handler |
|---|---|---|---|
| t1.r1 | sprocket | WID_SPROCKET_QUEUE | StoreSprocketBatch |
| t1.r2 | gear | WID_GEAR_QUEUE | StoreGearBatch |
| t1.r3 | flange | {++WID_FLANGE_QUEUE++} | StoreFlange |
| t1.r4 | {--carrier--} | {--WID_BEARING_QUEUE--} | {--StoreBearing--} |

[[figure fig01]]
Caption: Layout of the paint line

### 4.1 Paint curing {#paint-curing}

A painted widget cures {--ten--}{++five++} minutes before packing.
