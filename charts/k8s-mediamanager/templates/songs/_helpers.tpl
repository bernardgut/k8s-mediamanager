{{/* "true" when the songs job is on; refuses values with which it cannot work. Accepts: the root context */}}
{{- define "k8s-mediamanager.songs.enabled" -}}
{{- $v := .Values.songs -}}
{{- if ($v).enabled -}}
{{- if not .Values.plex.enabled }}{{ fail "songs needs plex.enabled" }}{{ end -}}
{{- if not (has (toString $v.mode) (list "apply" "plan")) -}}
{{- fail (printf "songs.mode must be apply or plan, got %v" $v.mode) -}}
{{- end -}}
{{- if not (and $v.plexToken.secret $v.plexToken.key) }}{{ fail "songs.plexToken needs secret and key" }}{{ end -}}
{{- if not $v.library.existingClaim }}{{ fail "songs.library.existingClaim is required: the volume with the folder Plex reads" }}{{ end -}}
{{- if not (regexMatch "^/[^/].*[^/]$" (toString $v.library.plexPath)) -}}
{{- fail (printf "songs.library.plexPath must be the folder as Plex sees it, got %v" $v.library.plexPath) -}}
{{- end -}}
{{- range $key := list "minutes" "perRun" -}}
{{- if not (regexMatch "^[1-9][0-9]{0,2}$" (toString (index $v $key))) -}}
{{- fail (printf "songs.%s must be a number of 1 to 999, got %v" $key (index $v $key)) -}}
{{- end -}}
{{- end -}}
{{- /* arr-sync writes the whole list of folders, and Plex drops those it leaves out with all their songs. */ -}}
{{- $sync := .Values.arrSync -}}
{{- $folders := (((($sync).apps).plex).section).locations -}}
{{- if and ($sync).enabled $folders -}}
{{- if not (and (kindIs "slice" $folders) (has (toString $v.library.plexPath) $folders)) -}}
{{- fail (printf "songs.library.plexPath %s must also stand in arrSync.apps.plex.section.locations, or arr-sync takes it out of Plex" $v.library.plexPath) -}}
{{- end -}}
{{- end -}}
{{- $names := list -}}
{{- range $i, $list := ($v.playlists | default list) -}}
{{- $name := toString $list.name -}}
{{- if not (regexMatch "^[A-Za-z0-9_-]{1,60}$" $name) -}}
{{- fail (printf "songs.playlists[%d].name must be letters, digits and dashes, got %v" $i $list.name) -}}
{{- end -}}
{{- if has $name $names }}{{ fail (printf "songs.playlists: %s is there twice" $name) }}{{ end -}}
{{- $names = append $names $name -}}
{{- if not (regexMatch "^[A-Za-z0-9]{22}$" (toString $list.spotify)) -}}
{{- fail (printf "songs.playlists: spotify of %s must be the 22 characters behind /playlist/ in the link" $list.name) -}}
{{- end -}}
{{- end -}}
true
{{- end -}}
{{- end }}

{{/* Name of the CronJob, at most 52 characters */}}
{{- define "k8s-mediamanager.songs.name" -}}
{{- printf "%s-songs" (include "k8s-mediamanager.fullname" . | trunc 46 | trimSuffix "-") -}}
{{- end }}

{{/* What the job reads, as JSON without secrets */}}
{{- define "k8s-mediamanager.songs.config" -}}
{{- $v := .Values.songs -}}
{{- $playlists := list -}}
{{- range $v.playlists -}}
{{- $playlists = append $playlists (dict "name" (toString .name) "title" (.title | default .name | toString) "spotify" (toString .spotify)) -}}
{{- end -}}
{{- toJson (dict
  "mode" $v.mode
  "folder" "/songs" "state" "/state" "work" "/work"
  "plexFolder" $v.library.plexPath
  "plex" (dict
    "url" (printf "http://%s-plex:%v" (include "k8s-mediamanager.fullname" .) .Values.plex.service.port)
    "tokenFile" (printf "/secrets/plex/%s" $v.plexToken.key))
  "minutes" (int $v.minutes) "perRun" (int $v.perRun) "pause" (list 4 9)
  "wrongVersion" (toString $v.wrongVersionPlaylist) "keepCopies" 30
  "playlists" $playlists) -}}
{{- end }}
