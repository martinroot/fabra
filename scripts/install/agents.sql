INSERT INTO agents
(code,slug,cat,title,role,pipeline,pipeline_v,inputs,tokens,price,unit,status,version,kind,host,endpoint,questions,io,contract_version)
VALUES
('G7601','text-copy','text','SEO-копирайтер','Мозги загружаются из agents/text-copy/AGENT.md','[]',1,'[]',26000,12.00,'1000 знаков','live','1','text','joblock-dev','/portal/ws/dc/text-copy','[]','{}','1')
ON DUPLICATE KEY UPDATE
  title=VALUES(title), price=VALUES(price), unit=VALUES(unit), status='live', kind='text', endpoint=VALUES(endpoint);

INSERT INTO agents
(code,slug,cat,title,role,pipeline,pipeline_v,inputs,tokens,price,unit,status,version,kind,host,endpoint,questions,io,contract_version)
VALUES
('ADEVOPS1','linux-doctor','devops','Linux / Website Doctor','Мозги загружаются из agents/linux-doctor/AGENT.md','[]',1,'[]',0,49.00,'job','live','1','workspace','joblock-dev','/portal/ws/dc/linux-doctor','[]','{}','3')
ON DUPLICATE KEY UPDATE
  title=VALUES(title), price=VALUES(price), unit=VALUES(unit), status='live', kind='workspace', endpoint=VALUES(endpoint), contract_version='3';


INSERT INTO agents
(code,slug,cat,title,role,pipeline,pipeline_v,inputs,tokens,price,unit,status,version,kind,host,endpoint,questions,io,contract_version)
VALUES
('AVIDEO1','video-creative','media','Видео-креатив','Мозги загружаются из agents/video-creative/AGENT.md','[]',1,'[]',0,149.00,'за ролик','live','1','workspace','joblock-dev','/portal/ws/dc/video-creative','[]','{}','3')
ON DUPLICATE KEY UPDATE
  title=VALUES(title), price=VALUES(price), unit=VALUES(unit), status='live', kind='workspace', endpoint=VALUES(endpoint), contract_version='3';
INSERT IGNORE INTO agent_budget_policy(agent_slug,max_retail_rub,max_provider_rub,max_model_calls,max_tool_calls,max_runtime_sec) VALUES
('text-copy',150,40,20,20,300),
('linux-doctor',1000,250,40,80,1200),
('video-creative',1500,500,40,80,1800);

INSERT IGNORE INTO agent_eval_cases(eval_id,agent_slug,title,input_text,expect_json,source_order,active) VALUES
('EVAL-TEXT-001','text-copy','Статья без анкеты','Напиши статью о декоративных кустарниках для сайта, 2000 символов','{"no_clarification":true,"min_chars":1500,"max_chars":3200}','',1),
('EVAL-TEXT-002','text-copy','Короткий SEO материал','Напиши SEO-текст о туе Смарагд, 1000 символов','{"no_clarification":true,"min_chars":700,"max_chars":1800}','',1);

-- MVP7 Battle Catalog
INSERT INTO agents(code,slug,cat,title,role,pipeline,pipeline_v,inputs,tokens,price,unit,status,version,kind,host,endpoint,questions,io,contract_version) VALUES
('APHOTO1','photo-restore','design','Реставрация старой фотографии','Agent Package v2','[]',1,'[]',0,79.00,'за фото','live','1','workspace','joblock-dev','/portal/ws/dc/photo-restore','[]','{}','3'),
('ANEURO1','neuro-photo','design','Нейро-фотосессия','Agent Package v2','[]',1,'[]',0,149.00,'за серию','live','1','workspace','joblock-dev','/portal/ws/dc/neuro-photo','[]','{}','3'),
('AWBIMG1','wb-model','market','Фото на модели для Ozon / WB','Agent Package v2','[]',1,'[]',0,99.00,'за кадр','live','1','workspace','joblock-dev','/portal/ws/dc/wb-model','[]','{}','3'),
('ASITEEDIT1','site-edits','development','Правки на сайте','Agent Package v2','[]',1,'[]',0,149.00,'за задачу','live','1','workspace','joblock-dev','/portal/ws/dc/site-edits','[]','{}','3'),
('ASITEBUILD1','site-builder','development','Создание сайта','Agent Package v2','[]',1,'[]',0,299.00,'за лендинг','live','1','workspace','joblock-dev','/portal/ws/dc/site-builder','[]','{}','3'),
('APARSER1','parser','data','Парсер страниц','Agent Package v2','[]',1,'[]',0,99.00,'за запуск','live','1','workspace','joblock-dev','/portal/ws/dc/parser','[]','{}','3'),
('APHPCODE1','php-coder','development','PHP / кодинг','Agent Package v2','[]',1,'[]',0,199.00,'за задачу','live','1','workspace','joblock-dev','/portal/ws/dc/php-coder','[]','{}','3'),
('AVOICE1','ai-voice','media','ИИ-озвучка','Agent Package v2','[]',1,'[]',0,49.00,'за минуту','live','1','workspace','joblock-dev','/portal/ws/dc/ai-voice','[]','{}','3')
ON DUPLICATE KEY UPDATE title=VALUES(title),price=VALUES(price),unit=VALUES(unit),status='live',kind=VALUES(kind),endpoint=VALUES(endpoint),contract_version='3';

INSERT IGNORE INTO agent_budget_policy(agent_slug,max_retail_rub,max_provider_rub,max_model_calls,max_tool_calls,max_runtime_sec) VALUES
('photo-restore',500,150,20,20,600),
('neuro-photo',1200,350,30,30,900),
('wb-model',800,250,25,25,900),
('site-edits',1500,300,40,80,1800),
('site-builder',2000,500,50,50,1800),
('parser',1000,250,30,50,1200),
('php-coder',2000,500,50,80,1800),
('ai-voice',800,200,30,30,900);

-- Fabra Presentation Flow
INSERT INTO agents(code,slug,cat,title,role,pipeline,pipeline_v,inputs,tokens,price,unit,status,version,kind,host,endpoint,questions,io,contract_version) VALUES
('APRES01','presentation-maker','documents','ИИ-презентация','Agent Package v2','[]',1,'[]',0,299.00,'за презентацию','live','1','workspace','joblock-dev','/portal/ws/dc/presentation-maker','[]','{}','3')
ON DUPLICATE KEY UPDATE title=VALUES(title),price=VALUES(price),unit=VALUES(unit),status='live',kind=VALUES(kind),endpoint=VALUES(endpoint),contract_version='3';
INSERT IGNORE INTO agent_budget_policy(agent_slug,max_retail_rub,max_provider_rub,max_model_calls,max_tool_calls,max_runtime_sec) VALUES
('presentation-maker',1000,200,30,20,1200);

-- Fabra Music: three narrow one-click agents
INSERT INTO agents(code,slug,cat,title,role,pipeline,pipeline_v,inputs,tokens,price,unit,status,version,kind,host,endpoint,questions,io,contract_version) VALUES
('AMUSREL','music-reels','media','ИИ-генератор трека для Reels','Agent Package v2','[]',1,'[]',0,9.00,'за генерацию','live','1','workspace','joblock-dev','/portal/ws/dc/music-reels','[]','{}','3'),
('AMUSVOC','music-vocal','media','ИИ-генератор песни с вокалом','Agent Package v2','[]',1,'[]',0,49.00,'за песню','live','1','workspace','joblock-dev','/portal/ws/dc/music-vocal','[]','{}','3'),
('AMUSLOF','music-lofi','media','ИИ-генератор Lo-Fi плейлистов','Agent Package v2','[]',1,'[]',0,39.00,'за плейлист','live','1','workspace','joblock-dev','/portal/ws/dc/music-lofi','[]','{}','3')
ON DUPLICATE KEY UPDATE title=VALUES(title),price=VALUES(price),unit=VALUES(unit),status='live',kind=VALUES(kind),endpoint=VALUES(endpoint),contract_version='3';
INSERT IGNORE INTO agent_budget_policy(agent_slug,max_retail_rub,max_provider_rub,max_model_calls,max_tool_calls,max_runtime_sec) VALUES
('music-reels',100,35,10,10,600),('music-vocal',300,100,20,10,900),('music-lofi',400,130,20,20,1800);
