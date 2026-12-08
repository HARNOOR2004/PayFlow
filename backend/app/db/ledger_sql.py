"""PostgreSQL functions and triggers that protect the append-only ledger."""

CREATE_LEDGER_CHECK_BALANCED_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION ledger_check_balanced()
RETURNS trigger AS $$
DECLARE
    entry_count INTEGER;
    debit_total NUMERIC;
    credit_total NUMERIC;
BEGIN
    SELECT
        COUNT(*),
        COALESCE(SUM(amount) FILTER (WHERE direction = 'DEBIT'), 0),
        COALESCE(SUM(amount) FILTER (WHERE direction = 'CREDIT'), 0)
    INTO entry_count, debit_total, credit_total
    FROM ledger_entries
    WHERE transaction_id = NEW.transaction_id;

    IF entry_count < 2 OR debit_total <> credit_total THEN
        RAISE EXCEPTION 'ledger transaction is not balanced';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

CREATE_LEDGER_BLOCK_MUTATION_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION ledger_block_mutation()
RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'ledger is append-only';
END;
$$ LANGUAGE plpgsql;
"""

# This deferred trigger checks the complete entry set at commit, after inserts finish.
CREATE_LEDGER_BALANCED_TRIGGER_SQL = """
CREATE CONSTRAINT TRIGGER ledger_entries_balanced
AFTER INSERT ON ledger_entries
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
EXECUTE FUNCTION ledger_check_balanced();
"""

CREATE_LEDGER_ENTRY_MUTATION_TRIGGER_SQL = """
CREATE TRIGGER ledger_entries_no_mutation
BEFORE UPDATE OR DELETE ON ledger_entries
FOR EACH ROW
EXECUTE FUNCTION ledger_block_mutation();
"""

CREATE_LEDGER_TRANSACTION_MUTATION_TRIGGER_SQL = """
CREATE TRIGGER ledger_transactions_no_mutation
BEFORE UPDATE OR DELETE ON ledger_transactions
FOR EACH ROW
EXECUTE FUNCTION ledger_block_mutation();
"""

DROP_LEDGER_BALANCED_TRIGGER_SQL = (
    "DROP TRIGGER IF EXISTS ledger_entries_balanced ON ledger_entries;"
)
DROP_LEDGER_ENTRY_MUTATION_TRIGGER_SQL = (
    "DROP TRIGGER IF EXISTS ledger_entries_no_mutation ON ledger_entries;"
)
DROP_LEDGER_TRANSACTION_MUTATION_TRIGGER_SQL = (
    "DROP TRIGGER IF EXISTS ledger_transactions_no_mutation ON ledger_transactions;"
)
DROP_LEDGER_CHECK_BALANCED_FUNCTION_SQL = "DROP FUNCTION IF EXISTS ledger_check_balanced();"
DROP_LEDGER_BLOCK_MUTATION_FUNCTION_SQL = "DROP FUNCTION IF EXISTS ledger_block_mutation();"

DROP_LEDGER_SQL = (
    DROP_LEDGER_BALANCED_TRIGGER_SQL,
    DROP_LEDGER_ENTRY_MUTATION_TRIGGER_SQL,
    DROP_LEDGER_TRANSACTION_MUTATION_TRIGGER_SQL,
    DROP_LEDGER_CHECK_BALANCED_FUNCTION_SQL,
    DROP_LEDGER_BLOCK_MUTATION_FUNCTION_SQL,
)
