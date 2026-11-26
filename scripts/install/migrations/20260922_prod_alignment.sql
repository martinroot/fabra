-- Fabra production alignment: 8 public services, one authoritative retail price.
-- Safe to run repeatedly on the current schema.
START TRANSACTION;

UPDATE agents SET price=7  WHERE slug='hair-style';
UPDATE agents SET price=6  WHERE slug='interior-design';
UPDATE agents SET price=6  WHERE slug='landscape-design';
UPDATE agents SET price=10 WHERE slug='logo-creator';
UPDATE agents SET price=19 WHERE slug='music-vocal';
UPDATE agents SET price=8  WHERE slug='neuro-photo';
UPDATE agents SET price=9  WHERE slug='photo-restore';
UPDATE agents SET price=41 WHERE slug='presentation-maker';

UPDATE agent_catalog_settings SET visible=0 WHERE agent_slug='ai-voice';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=7  WHERE agent_slug='hair-style';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=6  WHERE agent_slug='interior-design';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=6  WHERE agent_slug='landscape-design';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=10 WHERE agent_slug='logo-creator';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=19 WHERE agent_slug='music-vocal';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=8  WHERE agent_slug='neuro-photo';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=9  WHERE agent_slug='photo-restore';
UPDATE agent_catalog_settings SET visible=1,deleted=0,price_rub=41 WHERE agent_slug='presentation-maker';

UPDATE agent_commerce SET avg_price_rub=7  WHERE agent_slug='hair-style';
UPDATE agent_commerce SET avg_price_rub=6  WHERE agent_slug='interior-design';
UPDATE agent_commerce SET avg_price_rub=6  WHERE agent_slug='landscape-design';
UPDATE agent_commerce SET avg_price_rub=10 WHERE agent_slug='logo-creator';
UPDATE agent_commerce SET avg_price_rub=19 WHERE agent_slug='music-vocal';
UPDATE agent_commerce SET avg_price_rub=8  WHERE agent_slug='neuro-photo';
UPDATE agent_commerce SET avg_price_rub=9  WHERE agent_slug='photo-restore';
UPDATE agent_commerce SET avg_price_rub=41 WHERE agent_slug='presentation-maker';

COMMIT;
