"""Fake adsk.fusion: enum attributes resolve to their own names; no design is ever active."""


class _Enum:
    def __getattr__(self, name):
        return name


FeatureOperations = _Enum()
DesignTypes = _Enum()
ExtentDirections = _Enum()
CalculationAccuracy = _Enum()
MeshRefinementSettings = _Enum()


class Design:
    @staticmethod
    def cast(obj):
        return None
