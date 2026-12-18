-- Invented example: electricity bought at a set price and used by two technologies to meet one
-- demand. The test adds annual makers of electricity that cost more than the purchase.
INSERT INTO region(region) VALUES ('region');
INSERT INTO sector_label(sector) VALUES ('electricity');
INSERT INTO commodity(name, flag) VALUES ('source', 's'), ('elc', 'p'), ('demand', 'd');
INSERT INTO technology(tech, flag, sector) VALUES
    ('purchase', 'p', 'electricity'), ('use_a', 'p', 'electricity'), ('use_b', 'p', 'electricity');
INSERT INTO time_period(sequence, period, flag) VALUES (0, 2020, 'f'), (1, 2021, 'f');
INSERT INTO time_season(sequence, season, segment_fraction) VALUES (0, 'year', 1);
INSERT INTO time_of_day(sequence, tod, hours) VALUES (0, 'day', 12), (1, 'night', 12);
INSERT INTO demand(region, period, commodity, demand) VALUES ('region', 2020, 'demand', 10);
INSERT INTO efficiency(region, input_comm, tech, vintage, output_comm, efficiency) VALUES
    ('region', 'source', 'purchase', 2020, 'elc', 1),
    ('region', 'elc', 'use_a', 2020, 'demand', 1),
    ('region', 'elc', 'use_b', 2020, 'demand', 0.9);
INSERT INTO cost_variable(region, period, tech, vintage, cost) VALUES
    ('region', 2020, 'purchase', 2020, 20);
UPDATE metadata_real SET value = 0 WHERE element = 'global_discount_rate';
