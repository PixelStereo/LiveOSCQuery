# Dependency pins

## PixelStereo libraries: no tag needed

`pxs-core`, `pxs-qt`, `pxs-faust` and `pxs-flutter` are pinned to a **commit of their `main` branch whose CI passed on push**. They need no release and no tag.

- Never pin a commit that is only on a branch (a squash-merged branch commit is not on `main`), nor one whose `main` CI has not succeeded.
- Normally, merge the pull request the PixelStereo dependency bot opens. When pinning by hand, apply the same two conditions.
- For a transitive change, go in order: `pxs-core`, wait for its CI, then `pxs-qt` or `pxs-flutter`, wait for its CI, then the applications.
- Submodules declare `branch = main` in `.gitmodules`; the bot refuses to update them otherwise.

## Third-party dependencies

Pin the commit of a release tag published by the upstream project. When upstream publishes no tag, pin a commit and say why in the pull request.

## Application releases

Applications are still released by tagging their own repository (`v1.2.3`). Their version numbers come from those tags.
