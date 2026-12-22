-- Invented example: a reservoir (water in, electricity out) and a battery (electricity in and out)
-- in the planning reserve, with new gas capacity as the only other source of reserve.
INSERT INTO region(region) VALUES ('region');
INSERT INTO sector_label(sector) VALUES ('electricity');
INSERT INTO commodity(name, flag) VALUES
    ('water', 's'), ('gas', 's'), ('elc', 'p'), ('demand', 'd');
INSERT INTO technology(tech, flag, sector, reserve) VALUES
    ('reservoir', 'ps', 'electricity', 1),
    ('battery', 'ps', 'electricity', 1),
    ('gas_plant', 'p', 'electricity', 1),
    ('use', 'p', 'electricity', 0);
INSERT INTO time_period(sequence, period, flag) VALUES (0, 2020, 'e'), (1, 2025, 'f'), (2, 2030, 'f');
INSERT INTO time_season(sequence, season, segment_fraction) VALUES (0, 'year', 1);
INSERT INTO time_of_day(sequence, tod, hours) VALUES (0, 'hour', 24);
INSERT INTO demand(region, period, commodity, demand) VALUES ('region', 2025, 'demand', 100);
INSERT INTO efficiency(region, input_comm, tech, vintage, output_comm, efficiency) VALUES
    ('region', 'water', 'reservoir', 2020, 'elc', 1),
    ('region', 'elc', 'battery', 2020, 'elc', 1),
    ('region', 'gas', 'gas_plant', 2025, 'elc', 1),
    ('region', 'elc', 'use', 2025, 'demand', 1);
-- Temoa limits a storage unit's charging plus discharging to its rating, so passing 100 of
-- inflow through the reservoir in the one time slice takes 200 of capacity.
INSERT INTO existing_capacity(region, tech, vintage, capacity) VALUES
    ('region', 'reservoir', 2020, 200), ('region', 'battery', 2020, 10);
INSERT INTO cost_invest(region, tech, vintage, cost) VALUES ('region', 'gas_plant', 2025, 1);
INSERT INTO cost_variable(region, period, tech, vintage, cost) VALUES
    ('region', 2025, 'gas_plant', 2025, 10);
-- The reservoir is credited with 80 either way: 0.4 of its capacity (static) or 0.8 of its
-- output of 100 (dynamic).
INSERT INTO capacity_credit(region, period, tech, vintage, credit) VALUES
    ('region', 2025, 'reservoir', 2020, 0.4), ('region', 2025, 'gas_plant', 2025, 1);
INSERT INTO reserve_capacity_derate(region, season, tech, vintage, factor) VALUES
    ('region', 'year', 'reservoir', 2020, 0.8);
INSERT INTO planning_reserve_margin(region, margin) VALUES ('region', 0.15);
UPDATE metadata_real SET value = 0 WHERE element = 'global_discount_rate';
