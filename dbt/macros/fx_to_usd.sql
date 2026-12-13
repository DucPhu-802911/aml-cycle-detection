-- Generated from pipeline/config.py FX_TO_USD. Do not edit by hand.
-- Never falls back to 1.0: unknown or NULL currencies evaluate to NULL.
{% macro fx_rate_to_usd(col) -%}
CASE {{ col }}
    WHEN 'US Dollar' THEN 1.0
    WHEN 'Euro' THEN 1.1718
    WHEN 'UK Pound' THEN 1.2917
    WHEN 'Swiss Franc' THEN 1.0929
    WHEN 'Canadian Dollar' THEN 0.758
    WHEN 'Australian Dollar' THEN 0.7078
    WHEN 'Shekel' THEN 0.2961
    WHEN 'Saudi Riyal' THEN 0.2666
    WHEN 'Brazil Real' THEN 0.1771
    WHEN 'Yuan' THEN 0.1493
    WHEN 'Mexican Peso' THEN 0.0473
    WHEN 'Rupee' THEN 0.0136
    WHEN 'Ruble' THEN 0.0129
    WHEN 'Yen' THEN 0.0095
    WHEN 'Bitcoin' THEN 11881.62
    WHEN 'VND' THEN 3.852228514195462e-05
    ELSE NULL
END
{%- endmacro %}

{% test supported_currency(model, column_name) %}
SELECT {{ column_name }} AS invalid_currency
FROM {{ model }}
WHERE {{ column_name }} IS NULL
   OR {{ fx_rate_to_usd(column_name) }} IS NULL
{% endtest %}
