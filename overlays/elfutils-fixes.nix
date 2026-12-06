# Upstream elfutils 0.195 test fix for linkers that pack PT_LOAD segments
# without `-z separate-code` (ElyLD, lld, mold):
#
#   - `tests/backtrace-data.c:maps_lookup` computes a module's ELF load base
#     from `/proc/PID/maps` as `start - offset` of the matching VMA. That only
#     equals the ELF load bias when every PT_LOAD has `p_vaddr == p_offset`
#     (GNU ld's `-z separate-code` layout). When `libc.so.6` itself is linked
#     by ElyLD (packed PT_LOAD: `p_vaddr != p_offset`), `start - offset` on the
#     `r-xp` VMA is off by a page, causing `libdwfl` to mis-symbolize frames
#     inside `libc.so.6` and fail `run-backtrace-data.sh`.
#   - Fix `maps_lookup` to use the `start` of the preceding `offset == 0`
#     mapping for the same file (the true ELF load base for both separate-code
#     and packed layouts), so `run-backtrace-data.sh` actually executes and
#     passes (zero skipped tests, zero `test-nlist` hack).
final: prev: {
  elfutils = prev.elfutils.overrideAttrs (old: {
    postPatch = (old.postPatch or "") + ''
      substituteInPlace tests/backtrace-data.c \
        --replace-fail '  for (;;)
    {
      // 37e3c22000-37e3c23000 rw-p 00022000 00:11 49532 /lib64/ld-2.14.90.so */' \
                       '  char *zero_filename = NULL;
  unsigned long zero_start = 0;
  for (;;)
    {
      // 37e3c22000-37e3c23000 rw-p 00022000 00:11 49532 /lib64/ld-2.14.90.so */' \
        --replace-fail '      if (start <= addr && addr < end)
	{
	  i = fclose (f);
	  assert (i == 0);

	  *basep = start - offset;
	  return filename;
	}
      free (filename);
    }
  *basep = 0;' \
                       '      if (offset == 0 && *filename != 0)
	{
	  free (zero_filename);
	  zero_filename = strdup (filename);
	  assert (zero_filename);
	  zero_start = start;
	}
      if (start <= addr && addr < end)
	{
	  i = fclose (f);
	  assert (i == 0);

	  if (zero_filename != NULL && strcmp (zero_filename, filename) == 0)
	    *basep = zero_start;
	  else
	    *basep = start - offset;
	  free (zero_filename);
	  return filename;
	}
      free (filename);
    }
  free (zero_filename);
  *basep = 0;'
    '';
  });
}
