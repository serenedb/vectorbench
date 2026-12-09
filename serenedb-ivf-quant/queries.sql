-- SereneDB IVF: one block per group (docs/contracts.md section 5). All statements but the last are
-- setup, run once per point on every connection; the last is the query. {nprobe} and {width} come from
-- the ladder; $q $k $v $lo $hi $s are bound per query by client.py.
--
-- {nprobe} is sdb_ivf_search_nprobe: the clusters searched in every segment, nearest to the query
-- first. {width} is sdb_ann_rescore_width: a candidate from any segment is read back at full precision
-- while its code score plus width times the code's estimated error could still reach the k-th
-- full-precision score found so far; 0 answers from the codes.

-- group: none/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} ORDER BY emb <#> $q LIMIT $k;

-- group: exact/none/*
-- Exact: the engine's own brute force (sdb_ann_exact), every stored vector scored, split across workers.
SET sdb_ann_force_exact = on;
SELECT id FROM {index.relation} ORDER BY emb <#> $q LIMIT $k;

-- group: eq-10/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE cat10 = $v ORDER BY emb <#> $q LIMIT $k;

-- group: eq-1/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE cat100 = $v ORDER BY emb <#> $q LIMIT $k;

-- group: exact/eq-1/*
SET sdb_ann_force_exact = on;
SELECT id FROM {index.relation} WHERE cat100 = $v ORDER BY emb <#> $q LIMIT $k;

-- group: eq-0.1/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE cat1000 = $v ORDER BY emb <#> $q LIMIT $k;

-- group: range-10/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE num BETWEEN $lo AND $hi ORDER BY emb <#> $q LIMIT $k;

-- group: range-1/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE num BETWEEN $lo AND $hi ORDER BY emb <#> $q LIMIT $k;

-- group: and-1/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE cat10 = $v AND num BETWEEN $lo AND $hi ORDER BY emb <#> $q LIMIT $k;

-- group: corr/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE cluster = $v ORDER BY emb <#> $q LIMIT $k;

-- group: xcorr/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE cluster = $v ORDER BY emb <#> $q LIMIT $k;

-- group: lang/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE lang = $s ORDER BY emb <#> $q LIMIT $k;

-- group: xlang/*
SET sdb_ivf_search_nprobe = {nprobe};
SET sdb_ann_rescore_width = {width};
SELECT id FROM {index.relation} WHERE lang = $s ORDER BY emb <#> $q LIMIT $k;
