-- Safe to run more than once.

CREATE TABLE IF NOT EXISTS vendor_calendar (
    vendor_id     text    NOT NULL,
    calendar_date date    NOT NULL,
    is_open       boolean NOT NULL,
    PRIMARY KEY (vendor_id, calendar_date)
);

CREATE TABLE IF NOT EXISTS order_proposals (
    id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
    vendor_id     text        NOT NULL,
    item_id       text        NOT NULL,
    quantity      integer     NOT NULL CHECK (quantity > 0),
    delivery_date date        NOT NULL,
    status        text        NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'approved', 'sent', 'erp_rejected')),
    approved_by   text,
    approved_at   timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now(),

    -- Delivery to the ERP
    erp_reference        text,
    erp_rejection_reason text,
    delivery_attempts    integer NOT NULL DEFAULT 0,
    next_attempt_at      timestamptz,
    last_error           text,
    sent_at              timestamptz,

    -- Each column below is filled in exactly when the status says it should be.
    -- (A CHECK that evaluates to NULL passes, which is why status is NOT NULL.)
    CONSTRAINT approved_by_matches_status CHECK ((status = 'pending') = (approved_by IS NULL)),
    CONSTRAINT approved_at_matches_status CHECK ((status = 'pending') = (approved_at IS NULL)),
    CONSTRAINT next_attempt_matches_status CHECK ((status = 'approved') = (next_attempt_at IS NOT NULL)),
    CONSTRAINT erp_reference_matches_status CHECK ((status = 'sent') = (erp_reference IS NOT NULL)),
    CONSTRAINT sent_at_matches_status CHECK ((status = 'sent') = (sent_at IS NOT NULL)),
    CONSTRAINT rejection_matches_status CHECK ((status = 'erp_rejected') = (erp_rejection_reason IS NOT NULL))
);

-- Added after the first version. ALTER ... IF NOT EXISTS also updates a database
-- created before, so an existing volume keeps working.
-- The night batch's numbers behind each proposal, taken when it wrote the proposal.
-- Empty if the batch didn't send them.
ALTER TABLE order_proposals
    ADD COLUMN IF NOT EXISTS stock_on_hand integer CHECK (stock_on_hand >= 0), -- units in the warehouse
    ADD COLUMN IF NOT EXISTS daily_sales integer CHECK (daily_sales >= 0), -- average units sold per day
    ADD COLUMN IF NOT EXISTS on_order integer CHECK (on_order >= 0), -- ordered earlier, not arrived yet
    ADD COLUMN IF NOT EXISTS on_order_arrives date; -- when the next of those units arrive

-- The worker looks for approved proposals that are due.
CREATE INDEX IF NOT EXISTS order_proposals_due_for_delivery
    ON order_proposals (next_attempt_at) WHERE status = 'approved';

-- The review queue filters by status and vendor.
CREATE INDEX IF NOT EXISTS order_proposals_by_status_and_vendor
    ON order_proposals (status, vendor_id);

-- Demo only: lets the demo page switch how the fake ERP behaves.
CREATE TABLE IF NOT EXISTS fake_erp_mode (
    id   integer PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    mode text    NOT NULL DEFAULT 'normal' CHECK (mode IN ('normal', 'down', 'reject_all'))
);
INSERT INTO fake_erp_mode DEFAULT VALUES ON CONFLICT DO NOTHING;

-- Demo only: the orders the fake ERP has created. A real ERP keeps them when our
-- worker restarts, so the fake one keeps them here and not in the worker's memory.
-- Numbers start at 1,000,000: the seed's history uses ERP-000000 to ERP-999999.
CREATE TABLE IF NOT EXISTS fake_erp_orders (
    number   bigint GENERATED ALWAYS AS IDENTITY (START WITH 1000000) PRIMARY KEY,
    order_id text   NOT NULL UNIQUE
);
