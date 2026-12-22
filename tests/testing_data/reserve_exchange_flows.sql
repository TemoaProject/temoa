-- Invented example: regions A and B each have a load of 100 and a line of 30 each way. Energy is
-- cheap in A and dear in B, so A sends B all the line carries.
INSERT INTO region(region) VALUES ('A'), ('B');
INSERT INTO sector_label(sector) VALUES ('electricity');
INSERT INTO commodity(name, flag) VALUES ('fuel', 's'), ('elc', 'p'), ('demand', 'd');
INSERT INTO technology(tech, flag, sector, reserve, exchange) VALUES
    ('plant', 'p', 'electricity', 1, 0),
    ('line', 'p', 'electricity', 1, 1),
    ('use', 'p', 'electricity', 0, 0);
INSERT INTO time_period(sequence, period, flag) VALUES (0, 2020, 'e'), (1, 2025, 'f'), (2, 2030, 'f');
INSERT INTO time_season(sequence, season, segment_fraction) VALUES (0, 'year', 1);
INSERT INTO time_of_day(sequence, tod, hours) VALUES (0, 'hour', 24);
INSERT INTO demand(region, period, commodity, demand) VALUES
    ('A', 2025, 'demand', 100), ('B', 2025, 'demand', 100);
INSERT INTO efficiency(region, input_comm, tech, vintage, output_comm, efficiency) VALUES
    ('A', 'fuel', 'plant', 2025, 'elc', 1),
    ('B', 'fuel', 'plant', 2025, 'elc', 1),
    ('A-B', 'elc', 'line', 2020, 'elc', 1),
    ('B-A', 'elc', 'line', 2020, 'elc', 1),
    ('A', 'elc', 'use', 2025, 'demand', 1),
    ('B', 'elc', 'use', 2025, 'demand', 1);
INSERT INTO existing_capacity(region, tech, vintage, capacity) VALUES
    ('A-B', 'line', 2020, 30), ('B-A', 'line', 2020, 30);
INSERT INTO cost_invest(region, tech, vintage, cost) VALUES
    ('A', 'plant', 2025, 1), ('B', 'plant', 2025, 1);
INSERT INTO cost_variable(region, period, tech, vintage, cost) VALUES
    ('A', 2025, 'plant', 2025, 1), ('B', 2025, 'plant', 2025, 100);
INSERT INTO planning_reserve_margin(region, margin) VALUES ('A', 0.12), ('B', 0.12);
UPDATE metadata_real SET value = 0 WHERE element = 'global_discount_rate';
