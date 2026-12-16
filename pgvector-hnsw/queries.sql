-- pgvector HNSW: one block per group (docs/contracts.md section 5). All statements but the last are setup,
-- run once per point on every connection; the last is the query. {ef} and {os} come from the ladder; $q $k $v
-- $lo $hi $s are bound per query by client.py. The size's index block (settings.yml) shapes the query:
--   {index.order}  the ORDER BY its HNSW index answers;
--   {index.head}, {index.limit}  empty and $k when the graph's distance is the answer (10M, halfvec):
--       SELECT id FROM items WHERE ... ORDER BY emb_h <#> $q::halfvec(1024) LIMIT $k
--     and a rerank when the graph holds 1-bit codes (247M): the walk's first k x {os} rows by Hamming distance are
--     re-scored with the float32 vectors and the best k kept:
--       SELECT id FROM (SELECT id, emb FROM items WHERE ... ORDER BY binary_quantize(emb)::bit(1024) <~>
--         binary_quantize($q)::bit(1024) LIMIT ($k * {os})::int) c ORDER BY emb <#> $q LIMIT $k
--
-- {ef} picks the plan and its beam in one knob, so the ladder holds exactly one point per plan setting:
--   a number   the HNSW plan with hnsw.ef_search = {ef} (pgvector caps it at 1000); enable_sort = off, so the
--              order must come from the HNSW index;
--   btree      the B-tree plan: enable_indexscan = off, so the HNSW index is not used; the B-tree on the
--              filtered column finds the matching rows and Postgres sorts them by the same halfvec distance
--              (xcorr at 100k and 247M: by the float32 distance, as its index block sets {index.order}).
--   Left alone, the planner picks per query, and its pick changes with ef_search and the argument (at 10M it
--   takes the B-tree for eq-0.1 and xcorr at k >= 100, and for some corr clusters), so a ladder point would mix
--   plans; each point forces one, and the curve is the frontier over both.
--
-- Every HNSW point runs hnsw.iterative_scan = relaxed_order: when the filter rejects rows, or k is above
-- ef_search, the scan resumes the walk instead of returning short, up to hnsw.max_scan_tuples visited tuples
-- and hnsw.scan_mem_multiplier x work_mem (64MB), from the size's index block: 2,000,000 and 20 at 10M, high
-- enough that they never cut a walk short there (the default 20,000 tuples leaves every 1% k = 1000 query
-- short); at 247M the memory multiple is lower, as 32 clients share RAM with ~130 GB of shared_buffers. pgvector applies a filter to the
-- rows the walk returns, not inside the walk.
--
-- RESET ALL first: a connection runs every point of a group in turn and SET persists, so without it a point
-- would inherit the settings of the point before.
-- plan_cache_mode = force_custom_plan plans every execution with its real arguments, so the plan that runs is
-- the plan the driver's EXPLAIN checked.

-- group: none/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} ORDER BY {index.order} LIMIT {index.limit};

-- group: exact/none/*
-- Exact: a (parallel) sequential scan scoring every float32 vector; the HNSW index is on another expression.
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SELECT id FROM {index.relation} ORDER BY emb <#> $q LIMIT $k;

-- group: eq-10/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE cat10 = $v ORDER BY {index.order} LIMIT {index.limit};

-- group: eq-1/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE cat100 = $v ORDER BY {index.order} LIMIT {index.limit};

-- group: exact/eq-1/*
-- Exact: the B-tree on cat100 finds the matching rows, every one of them is scored at float32.
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SELECT id FROM {index.relation} WHERE cat100 = $v ORDER BY emb <#> $q LIMIT $k;

-- group: eq-0.1/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE cat1000 = $v ORDER BY {index.order} LIMIT {index.limit};

-- group: range-10/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE num BETWEEN $lo AND $hi ORDER BY {index.order} LIMIT {index.limit};

-- group: range-1/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE num BETWEEN $lo AND $hi ORDER BY {index.order} LIMIT {index.limit};

-- group: and-1/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE cat10 = $v AND num BETWEEN $lo AND $hi ORDER BY {index.order} LIMIT {index.limit};

-- group: corr/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE cluster = $v ORDER BY {index.order} LIMIT {index.limit};

-- group: xcorr/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE cluster = $v ORDER BY {index.order} LIMIT {index.limit};

-- group: lang/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE lang = $s ORDER BY {index.order} LIMIT {index.limit};

-- group: xlang/*
RESET ALL;
SET plan_cache_mode = force_custom_plan;
SET hnsw.iterative_scan = relaxed_order;
SET hnsw.max_scan_tuples = {index.max_scan_tuples};
SET hnsw.scan_mem_multiplier = {index.scan_mem_multiplier};
SELECT set_config('hnsw.ef_search', CASE '{ef}' WHEN 'btree' THEN '40' ELSE '{ef}' END, false), set_config('enable_sort', CASE '{ef}' WHEN 'btree' THEN 'on' ELSE 'off' END, false), set_config('enable_indexscan', CASE '{ef}' WHEN 'btree' THEN 'off' ELSE 'on' END, false);
SELECT id FROM {index.head}{index.relation} WHERE lang = $s ORDER BY {index.order} LIMIT {index.limit};
