-- The annual flow tables, as in temoa_schema_v4.sql, for output databases made before they
-- were added to the schema.

BEGIN;

CREATE TABLE IF NOT EXISTS output_curtailment_annual
(
    scenario    TEXT,
    region      TEXT,
    sector      TEXT,
    period      INTEGER
        REFERENCES time_period (period),
    input_comm  TEXT
        REFERENCES commodity (name),
    tech        TEXT
        REFERENCES technology (tech),
    vintage     INTEGER
        REFERENCES time_period (period),
    output_comm TEXT
        REFERENCES commodity (name),
    curtailment REAL,
    units       TEXT,
    PRIMARY KEY (region, scenario, period, input_comm, tech, vintage, output_comm)
);

CREATE TABLE IF NOT EXISTS output_flow_in_annual
(
    scenario    TEXT,
    region      TEXT,
    sector      TEXT
        REFERENCES sector_label (sector),
    period      INTEGER
        REFERENCES time_period (period),
    input_comm  TEXT
        REFERENCES commodity (name),
    tech        TEXT
        REFERENCES technology (tech),
    vintage     INTEGER
        REFERENCES time_period (period),
    output_comm TEXT
        REFERENCES commodity (name),
    flow        REAL,
    units       TEXT,
    PRIMARY KEY (region, scenario, period, input_comm, tech, vintage, output_comm)
);

CREATE TABLE IF NOT EXISTS output_flow_out_annual
(
    scenario    TEXT,
    region      TEXT,
    sector      TEXT
        REFERENCES sector_label (sector),
    period      INTEGER
        REFERENCES time_period (period),
    input_comm  TEXT
        REFERENCES commodity (name),
    tech        TEXT
        REFERENCES technology (tech),
    vintage     INTEGER
        REFERENCES time_period (period),
    output_comm TEXT
        REFERENCES commodity (name),
    flow        REAL,
    units       TEXT,
    PRIMARY KEY (region, scenario, period, input_comm, tech, vintage, output_comm)
);

COMMIT;
