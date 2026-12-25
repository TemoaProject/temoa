-- Invented example: 90 of existing gas meets 100 of demand; the other 10 is left unserved by an
-- unlimited technology in the reserve set. New peaking capacity is the only other source of
-- reserve, and its output costs more than leaving load unserved.
INSERT INTO region(region) VALUES ('region');
INSERT INTO sector_label(sector) VALUES ('electricity');
INSERT INTO commodity(name, flag) VALUES ('gas', 's'), ('elc', 'p'), ('demand', 'd');
INSERT INTO technology(tech, flag, sector, reserve, unlim_cap) VALUES
    ('gas_plant', 'p', 'electricity', 1, 0),
    ('peaker', 'p', 'electricity', 1, 0),
    ('unserved', 'p', 'electricity', 1, 1),
    ('use', 'p', 'electricity', 0, 0);
INSERT INTO time_period(sequence, period, flag) VALUES (0, 2020, 'e'), (1, 2025, 'f'), (2, 2030, 'f');
INSERT INTO time_season(sequence, season, segment_fraction) VALUES (0, 'year', 1);
INSERT INTO time_of_day(sequence, tod, hours) VALUES (0, 'hour', 24);
INSERT INTO demand(region, period, commodity, demand) VALUES ('region', 2025, 'demand', 100);
INSERT INTO efficiency(region, input_comm, tech, vintage, output_comm, efficiency) VALUES
    ('region', 'gas', 'gas_plant', 2020, 'elc', 1),
    ('region', 'gas', 'peaker', 2025, 'elc', 1),
    ('region', 'gas', 'unserved', 2025, 'elc', 1),
    ('region', 'elc', 'use', 2025, 'demand', 1);
INSERT INTO existing_capacity(region, tech, vintage, capacity) VALUES
    ('region', 'gas_plant', 2020, 90);
INSERT INTO cost_invest(region, tech, vintage, cost) VALUES ('region', 'peaker', 2025, 1);
INSERT INTO cost_variable(region, period, tech, vintage, cost) VALUES
    ('region', 2025, 'gas_plant', 2020, 10),
    ('region', 2025, 'peaker', 2025, 2000),
    ('region', 2025, 'unserved', 2025, 1000);
INSERT INTO capacity_credit(region, period, tech, vintage, credit) VALUES
    ('region', 2025, 'gas_plant', 2020, 1), ('region', 2025, 'peaker', 2025, 1);
INSERT INTO planning_reserve_margin(region, margin) VALUES ('region', 0.12);
UPDATE metadata_real SET value = 0 WHERE element = 'global_discount_rate';
