--
-- PostgreSQL database dump
--

\restrict azs7BKQbv1cdU6oGek1JHw60F08Q0H8IQO9tz1QeJ1Y67AfsuyoLEGWWWbueYTd

-- Dumped from database version 17.12 (Homebrew)
-- Dumped by pg_dump version 17.12 (Homebrew)

SET statement_timeout = 0;
SET lock_timeout = 0;
SET idle_in_transaction_session_timeout = 0;
SET transaction_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;
SET xmloption = content;
SET client_min_messages = warning;
SET row_security = off;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: samples; Type: TABLE; Schema: public; Owner: -
--

CREATE TABLE public.samples (
    id integer,
    reading bigint,
    label text
);


--
-- PostgreSQL database dump complete
--

\unrestrict azs7BKQbv1cdU6oGek1JHw60F08Q0H8IQO9tz1QeJ1Y67AfsuyoLEGWWWbueYTd

