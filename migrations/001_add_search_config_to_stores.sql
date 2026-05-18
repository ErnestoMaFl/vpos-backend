-- ============================================================
-- VPOS — Migración Fase 1: Configuración de búsqueda por tienda
-- ============================================================
-- Añade la columna search_config a la tabla stores.
-- Permite que cada tienda ajuste los umbrales de arbitraje de Meilisearch
-- (winner / ambiguous / no_match) sin redeploy del backend.
--
-- Ejemplo de configuración:
-- {
--   "winner_threshold": 0.75,
--   "ambiguous_threshold": 0.40,
--   "max_ambiguous_results": 5,
--   "use_semantic_search": false,
--   "semantic_ratio": 0.5
-- }
--
-- Ejecutar UNA sola vez por proyecto.
-- ============================================================

ALTER TABLE public.stores
ADD COLUMN IF NOT EXISTS search_config JSONB NOT NULL DEFAULT jsonb_build_object(
    'winner_threshold', 0.75,
    'ambiguous_threshold', 0.40,
    'max_ambiguous_results', 5,
    'use_semantic_search', false,
    'semantic_ratio', 0.5
);

-- Documentación de la columna para que aparezca en el dashboard de Supabase
COMMENT ON COLUMN public.stores.search_config IS
'Umbrales y opciones de búsqueda por tienda. Modificable sin redeploy. Estructura: {winner_threshold, ambiguous_threshold, max_ambiguous_results, use_semantic_search, semantic_ratio}';

-- Para validación opcional del schema (descomenta si quieres enforcement estricto):
-- ALTER TABLE public.stores
-- ADD CONSTRAINT search_config_shape CHECK (
--     search_config ? 'winner_threshold' AND
--     search_config ? 'ambiguous_threshold' AND
--     (search_config->>'winner_threshold')::numeric BETWEEN 0 AND 1 AND
--     (search_config->>'ambiguous_threshold')::numeric BETWEEN 0 AND 1
-- );
