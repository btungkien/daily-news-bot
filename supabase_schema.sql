-- Chạy script này trong Supabase SQL Editor của project:
-- https://avkpkvuzqmanveffpnaz.supabase.co

create table if not exists public.sources (
  id bigserial primary key,
  name text not null,
  rss_url text not null unique,
  created_at timestamptz not null default now()
);

create table if not exists public.keywords (
  id bigserial primary key,
  term text not null unique,
  created_at timestamptz not null default now()
);

create table if not exists public.articles (
  id bigserial primary key,
  source_name text,
  title text not null,
  link text not null unique,
  summary text,
  matched_keywords text,
  published_at timestamptz,
  created_at timestamptz not null default now()
);

-- Bảng lưu danh sách từ khóa & email đăng ký nhận Google Alert
create table if not exists public.alert_subscriptions (
  id bigserial primary key,
  email text not null,
  keywords text not null,
  match_all boolean not null default false,
  max_results integer not null default 10,
  is_active boolean not null default true,
  last_checked_at timestamptz,
  created_at timestamptz not null default now(),
  unique (email, keywords)
);

-- Bảng lưu lịch sử thông báo trên website & chống gửi trùng email
create table if not exists public.alert_notifications (
  id bigserial primary key,
  subscription_id bigint references public.alert_subscriptions(id) on delete cascade,
  email text not null,
  keyword_query text not null,
  source_name text,
  title text not null,
  link text not null,
  summary text,
  matched_keywords text,
  published_at timestamptz,
  email_sent boolean not null default false,
  email_error text,
  is_read boolean not null default false,
  created_at timestamptz not null default now(),
  unique (subscription_id, link)
);

create index if not exists idx_alert_notifications_created_at
  on public.alert_notifications (created_at desc);

create index if not exists idx_alert_notifications_unread
  on public.alert_notifications (is_read, created_at desc);

-- Tắt RLS để backend dùng SUPABASE_KEY (anon/publishable) có thể đọc/ghi giống các bảng cũ
alter table public.alert_subscriptions disable row level security;
alter table public.alert_notifications disable row level security;

-- Cấp quyền đọc/ghi bảng và sequence cho role anon / authenticated / service_role
grant usage on schema public to anon, authenticated, service_role;
grant all privileges on table
  public.sources,
  public.keywords,
  public.articles,
  public.alert_subscriptions,
  public.alert_notifications
to anon, authenticated, service_role;
grant usage, select on all sequences in schema public to anon, authenticated, service_role;

-- Làm mới schema cache của Supabase PostgREST ngay lập tức
notify pgrst, 'reload schema';
