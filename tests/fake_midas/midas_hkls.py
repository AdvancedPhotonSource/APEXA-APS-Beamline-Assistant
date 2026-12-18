class Lattice:
    def __init__(self, *a):
        self.a = a


class SpaceGroup:
    @classmethod
    def from_number(cls, n):
        return cls()
