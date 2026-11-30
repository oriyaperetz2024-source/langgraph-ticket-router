# Stage 1 database ERD

Verified against the live PostgreSQL catalog for `club-chatbot` and the three applied Stage 1 SQL migrations. The diagrams cover the two Stage 1 schemas.

## Inventory schema

```mermaid
erDiagram
    suppliers ||--o{ supplier_products : "offers"
    products ||--o{ supplier_products : "has offers"
    supplier_products ||--o{ price_breaks : "has tiers"
    products ||--o| stock : "has stock"
    products ||--o{ sales_history : "has sales"
    suppliers ||..o{ supplier_messages : "sends"
    supplier_messages ||..o| demo_state : "selected by"
    demo_state ||..o{ purchase_orders : "has orders"
    suppliers ||..o{ purchase_orders : "receives orders"
    purchase_orders ||..o{ po_lines : "contains"
    supplier_products ||..o{ po_lines : "prices"
    demo_state ||..o{ agent_decisions : "has decisions"
    agent_decisions {
        uuid id PK
        uuid run_id FK
        date decision_date
        text decision
    }
    demo_state {
        boolean singleton PK
        uuid run_id UK
        text scenario FK
        date clock_date
        date deadline
        text[] active_skus
        numeric budget "numeric(12,2)"
        text currency
    }
    po_lines {
        uuid order_id PK, FK
        text supplier FK
        text sku PK, FK
        integer quantity
        numeric unit_price "numeric(12,2)"
    }
    price_breaks {
        text supplier PK, FK
        text sku PK, FK
        integer minimum_units PK
        numeric unit_price "numeric(12,2)"
    }
    products {
        text sku PK
        text name
        text unit_name
        integer baseline_daily_units
        integer cumulative_cap
    }
    purchase_orders {
        uuid id PK
        uuid run_id FK
        text supplier FK
        text idempotency_key
        jsonb request_lines
        text status
        numeric merchandise "numeric(16,2)"
        numeric order_fee "numeric(12,2)"
        numeric shipping "numeric(12,2)"
        numeric total "numeric(16,2); generated"
        date drafted_on
        date sent_on "nullable"
        date due_on "nullable"
        date received_on "nullable"
    }
    sales_history {
        text sku PK, FK
        date sale_date PK
        integer units
        text annotation "nullable"
    }
    stock {
        text sku PK, FK
        integer on_hand
        integer safety_stock
    }
    supplier_messages {
        text scenario PK
        text supplier FK
        text message
    }
    supplier_products {
        text supplier PK, FK
        text sku PK, FK
        numeric unit_price "numeric(12,2)"
        integer master_lead_days
        integer pack
        integer moq
    }
    suppliers {
        text supplier PK
        text name
        numeric order_fee "numeric(12,2)"
        numeric shipping_fee "numeric(12,2)"
        numeric free_shipping_at "numeric(12,2)"
        numeric minimum_merchandise "numeric(12,2)"
    }
```

`PK` marks primary-key columns, `FK` marks foreign-key columns, and `UK` marks a single-column unique constraint. Columns marked `PK` within one table form its primary key together. Solid lines indicate that the full foreign key is part of the child’s primary key. Dashed lines indicate other foreign keys. Numeric precision and nullable data columns are labeled. The generated `purchase_orders.total` column has no separate `NOT NULL` constraint in the catalog.

### Table purposes

| Table | Purpose |
| --- | --- |
| `agent_decisions` | Dated decision text logged against the current run UUID. |
| `demo_state` | Singleton row for the current scenario and run. Holds the run UUID, simulated clock, deadline, active SKU array, budget, and currency. |
| `po_lines` | One priced SKU line per order. Two composite foreign keys require the line supplier to match its order supplier and the SKU to be offered by that supplier. |
| `price_breaks` | All-unit discount tiers for a specific supplier offer. Each tier is identified by the minimum quantity at which it applies. |
| `products` | SKU catalog with unit names, baseline daily demand, and trusted cumulative purchase caps. |
| `purchase_orders` | Order headers for the current run and supplier. Stores status, idempotency information, priced totals, and lifecycle dates. PostgreSQL generates `total` from merchandise, order fee, and shipping. |
| `sales_history` | Daily units sold per SKU with an optional annotation. The RPC exposes the `(sku, sale_date)` primary key as the stable `sales_id`. |
| `stock` | Current on-hand quantity and safety stock for one SKU. The application derives on-order quantity from sent, unreceived order lines. |
| `supplier_messages` | One supplier message per scenario, stored as untrusted evidence. Its scenario key is referenced by the singleton demo state. |
| `supplier_products` | Supplier offers by SKU. Joins suppliers and products in a many-to-many relationship and stores the base price, master lead time, pack size, and minimum order quantity. |
| `suppliers` | Supplier master records and order-level fees, free-shipping thresholds, and minimum merchandise amounts. |

### Foreign keys and cardinalities

Every child row has exactly one parent for each foreign key below. The cardinalities describe the database constraints. For example, the order RPC requires a line for every draft, while a header can exist without lines under the foreign-key constraints alone.

| Child foreign key | Referenced parent key | Parent to child |
| --- | --- | --- |
| `agent_decisions(run_id)` | `demo_state(run_id)` | One to zero or many |
| `demo_state(scenario)` | `supplier_messages(scenario)` | One to zero or one |
| `po_lines(order_id, supplier)` | `purchase_orders(id, supplier)` | One to zero or many |
| `po_lines(supplier, sku)` | `supplier_products(supplier, sku)` | One to zero or many |
| `price_breaks(supplier, sku)` | `supplier_products(supplier, sku)` | One to zero or many |
| `purchase_orders(run_id)` | `demo_state(run_id)` | One to zero or many |
| `purchase_orders(supplier)` | `suppliers(supplier)` | One to zero or many |
| `sales_history(sku)` | `products(sku)` | One to zero or many |
| `stock(sku)` | `products(sku)` | One to zero or one |
| `supplier_messages(supplier)` | `suppliers(supplier)` | One to zero or many |
| `supplier_products(sku)` | `products(sku)` | One to zero or many |
| `supplier_products(supplier)` | `suppliers(supplier)` | One to zero or many |

The `demo_state.singleton` primary key and its check constraint allow at most one state row across all scenarios. Its unique `run_id` is the parent key for orders and decisions. `purchase_orders` additionally has compound unique constraints on `(id, supplier)` and `(run_id, idempotency_key)`. The former supports the line-to-order foreign key. The latter keeps an idempotency key unique within a run. The `active_skus` array and `request_lines` JSON are validated by application logic and have no foreign keys.

## Checkpoint schema

```mermaid
erDiagram
    checkpoint_blobs {
        text thread_id PK
        text checkpoint_ns PK
        text channel PK
        text version PK
        text type
        bytea blob "nullable"
    }
    checkpoint_migrations {
        integer v PK
    }
    checkpoint_writes {
        text thread_id PK
        text checkpoint_ns PK
        text checkpoint_id PK
        text task_id PK
        integer idx PK
        text channel
        text type "nullable"
        bytea blob
        text task_path
    }
    checkpoints {
        text thread_id PK
        text checkpoint_ns PK
        text checkpoint_id PK
        text parent_checkpoint_id "nullable"
        text type "nullable"
        jsonb checkpoint
        jsonb metadata
    }
```

| Table | Purpose |
| --- | --- |
| `checkpoint_blobs` | Versioned channel payloads keyed by thread, namespace, channel, and version. |
| `checkpoint_migrations` | Integer migration versions for the frozen saver schema. The deployed ledger contains versions 0–9. |
| `checkpoint_writes` | Pending task writes keyed by thread, namespace, checkpoint, task, and write index. Also stores the task path. |
| `checkpoints` | Serialized checkpoint and metadata for a thread, namespace, and checkpoint ID. The optional parent ID is a saver convention. |

The checkpoint schema has no declared foreign keys. The pinned saver associates writes with checkpoints by thread, namespace, and checkpoint ID. It resolves channel blobs using thread, namespace, channel, and version from the checkpoint state. Parent checkpoint IDs are also resolved by the saver. These associations have no database-enforced cardinalities. The migration ledger stands alone. There are no foreign keys between the inventory and checkpoint schemas.
