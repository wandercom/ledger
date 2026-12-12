--
-- PostgreSQL database dump
--

\restrict LOy9mKUWgYx44eooMmduh0X0HsRZvLZtUKcHLocdGkNUzblWDH432WdFYwGi7e8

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
    audit_note text,
    reading integer
);


--
-- PostgreSQL database dump complete
--

\unrestrict LOy9mKUWgYx44eooMmduh0X0HsRZvLZtUKcHLocdGkNUzblWDH432WdFYwGi7e8

