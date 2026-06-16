"""
Legacy background / feather workflow notes.

The main app now runs with `ENABLE_SCENE_BG_TOOLS = False` in
`ui/widgets/edit_video_widget.py`, so the background-mask UI is hidden and
disabled at runtime.

Nothing was deleted from the main scene editor logic. The existing background
implementation is still kept in `EditVideoWidget` via methods named:

- `_bg_preview_active`
- `_scene_bg_visible_at_playhead`
- `_compose_scene_preview_pixmap`
- `_build_horizontal_alpha_mask`
- `_scene_bg_filter`
- `_scene_bg_alpha_expr`
- `_toggle_scene_bg_panel`
- `_on_scene_bg_changed`
- `_set_scene_bg_position_pct`
- `_set_scene_bg_feather_pct`
- `_set_scene_bg_rect_pct`
- `_set_scene_bg_range`
- `_toggle_scene_bg_rotation`
- `_toggle_scene_bg_layer_order`
- `_set_scene_bg_layer_order`
- `_sync_scene_bg_ui`

UI parts still present in the main file and ready to reconnect later:

- `SceneBgTrackWidget`
- `SceneMaskOverlayWidget`
- `bg_card`
- `bg_track`
- `bg_overlay`

To restore the feature later:

1. Set `ENABLE_SCENE_BG_TOOLS = True` in `edit_video_widget.py`.
2. Unhide the background card / track / overlay in `_build_scene_tab`.
3. Re-enable loading saved background settings in `_load_settings` if needed.
"""

LEGACY_BG_METHOD_PREFIX = "_scene_bg_"
