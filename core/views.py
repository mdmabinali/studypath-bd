from django.shortcuts import render


def home(request):
    """Render the StudyPath BD Phase 1 prototype interface."""
    return render(request, 'core/index.html')
