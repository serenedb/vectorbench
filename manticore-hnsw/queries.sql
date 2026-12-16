-- Manticore Search HNSW: one block per group (docs/contracts.md section 5). The KNN knobs live in the knn()
-- options: {ef} is the beam per disk chunk (floored at k, or k x oversampling with rescore), {rescore} 0 answers
-- from the codes, {os} is oversampling (a float literal; only read when rescore = 1), {et} early termination.
-- $q is the vector literal (f1,...,f1024), $k the LIMIT; client.py binds $q $k $v $lo $hi $s per query.
-- {thr} caps the threads one query uses (OPTION threads, at most 8 = one per chunk, the default). Exact groups force brute
-- force (fullscan=1): knn_dist() from the stored float vectors, on every thread.

-- group: none/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) LIMIT $k OPTION threads={thr};

-- group: exact/none/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {fullscan=1, rescore=0}) LIMIT $k;

-- group: eq-10/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND cat10 = $v LIMIT $k OPTION threads={thr};

-- group: eq-1/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND cat100 = $v LIMIT $k OPTION threads={thr};

-- group: exact/eq-1/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {fullscan=1, rescore=0}) AND cat100 = $v LIMIT $k;

-- group: eq-0.1/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND cat1000 = $v LIMIT $k OPTION threads={thr};

-- group: range-10/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND num BETWEEN $lo AND $hi LIMIT $k OPTION threads={thr};

-- group: range-1/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND num BETWEEN $lo AND $hi LIMIT $k OPTION threads={thr};

-- group: and-1/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND cat10 = $v AND num BETWEEN $lo AND $hi LIMIT $k OPTION threads={thr};

-- group: corr/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND `cluster` = $v LIMIT $k OPTION threads={thr};

-- group: xcorr/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND `cluster` = $v LIMIT $k OPTION threads={thr};

-- group: lang/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND lang = $s LIMIT $k OPTION threads={thr};

-- group: xlang/*
SELECT id FROM {index.table} WHERE knn(emb, $q, {ef={ef}, rescore={rescore}, oversampling={os}, early_termination={et}}) AND lang = $s LIMIT $k OPTION threads={thr};
