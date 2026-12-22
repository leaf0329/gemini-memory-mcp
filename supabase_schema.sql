-- 1. 启用 pgvector 向量扩展
create extension if not exists vector;

-- 2. 创建分层记忆表（灵魂 / 事实 / 用户 / 话题 + 原话溯源 + 过时标记）
create table if not exists public.memories (
  id uuid primary key default gen_random_uuid(),
  layer text not null check (layer in ('soul', 'fact', 'user', 'topic')),
  keywords text[] not null default '{}',
  summary text not null,
  raw_quote text,
  status text not null default 'active' check (status in ('active', 'archived')),
  superseded_reason text,
  embedding vector(1024) not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

-- 3. 开启行级安全（仅允许服务端 Secret / service_role Key 访问，禁止匿名公开读取）
alter table public.memories enable row level security;

-- 4. 建立 HNSW 向量索引与常规过滤索引
create index if not exists memories_embedding_idx
  on public.memories
  using hnsw (embedding vector_cosine_ops);

create index if not exists memories_status_layer_idx
  on public.memories (status, layer, created_at desc);

-- 5. 创建两阶段检索 RPC（第一阶段只返回精简摘要，省 Token）
create or replace function public.match_memories (
  query_embedding vector(1024),
  match_threshold double precision default 0.70,
  match_count integer default 6,
  filter_layer text default null
)
returns table (
  id uuid,
  layer text,
  keywords text[],
  summary text,
  similarity double precision,
  created_at timestamptz
)
language sql stable
as $$
  select
    m.id,
    m.layer,
    m.keywords,
    m.summary,
    1 - (m.embedding <=> query_embedding) as similarity,
    m.created_at
  from public.memories m
  where m.status = 'active'
    and (filter_layer is null or m.layer = filter_layer)
    and 1 - (m.embedding <=> query_embedding) >= match_threshold
  order by m.embedding <=> query_embedding asc
  limit match_count;
$$;

-- 6. 显式授予后端 service_role 表级与函数执行权限，并锁死外部匿名访问
grant usage on schema public to service_role;
grant select, insert, update, delete on table public.memories to service_role;
revoke all on function public.match_memories(vector, double precision, integer, text) from public, anon, authenticated;
grant execute on function public.match_memories(vector, double precision, integer, text) to service_role;
