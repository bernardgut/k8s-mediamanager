{{/* "true" when the comics job is on; refuses values with which it cannot work. Accepts: the root context */}}
{{- define "k8s-mediamanager.comics.enabled" -}}
{{- $v := .Values.comics -}}
{{- if ($v).enabled -}}
{{- if not (has (toString $v.mode) (list "apply" "plan")) -}}
{{- fail (printf "comics.mode must be apply or plan, got %v" $v.mode) -}}
{{- end -}}
{{- if not (regexMatch "^https://[a-z0-9.-]+/?$" (toString $v.url)) -}}
{{- fail (printf "comics.url must be https:// and a host name, got %v" $v.url) -}}
{{- end -}}
{{- if not (regexMatch "^[1-9][0-9]{0,2}$" (toString $v.minutes)) -}}
{{- fail (printf "comics.minutes must be a number of 1 or more, got %v" $v.minutes) -}}
{{- end -}}
{{- if not $v.networkPolicy.egressFQDNs }}{{ fail "comics.networkPolicy.egressFQDNs must name the servers with the files" }}{{ end -}}
{{- $names := list -}}
{{- range $i, $series := ($v.series | default list) -}}
{{- $name := ($series).name -}}
{{- if not (and (kindIs "string" $name) (regexMatch "[\\pL\\pN]{2}" $name)) -}}
{{- fail (printf "comics.series[%d].name must be a title, in quotes if it looks like a number, got %v" $i $name) -}}
{{- end -}}
{{- if has $name $names }}{{ fail (printf "comics.series: %s is there twice" $name) }}{{ end -}}
{{- $names = append $names $name -}}
{{- $unknown := without (keys $series) "name" "since" -}}
{{- if $unknown }}{{ fail (printf "comics.series: %s has an unknown key %s" $name (join ", " $unknown)) }}{{ end -}}
{{- if not (regexMatch "^20[0-9]{2}$" (toString $series.since)) -}}
{{- fail (printf "comics.series: since of %s must be a year, got %v" $name $series.since) -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end }}

{{/* Name of the CronJob, at most 52 characters */}}
{{- define "k8s-mediamanager.comics.name" -}}
{{- printf "%s-comics" (include "k8s-mediamanager.fullname" . | trunc 45 | trimSuffix "-") -}}
{{- end }}

{{/* What the job reads, as JSON */}}
{{- define "k8s-mediamanager.comics.config" -}}
{{- $v := .Values.comics -}}
{{- $series := list -}}
{{- range $v.series }}{{ $series = append $series (dict "name" .name "since" (int .since)) }}{{ end -}}
{{- toJson (dict "mode" $v.mode "url" $v.url "library" "/comics" "minutes" (int $v.minutes) "series" $series) -}}
{{- end }}
