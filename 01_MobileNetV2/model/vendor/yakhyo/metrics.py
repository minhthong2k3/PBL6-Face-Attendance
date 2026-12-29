# PBL6 keeps only the CosFace classifier. See LICENSE.
import torch
import torch.nn as nn
import torch.nn.functional as F


class MarginCosineProduct(nn.Module):
    """Reference: <CosFace: Large Margin Cosine Loss for Deep Face Recognition>"""

    def __init__(self, in_features, out_features, s=30.0, m=0.40):
        super(MarginCosineProduct, self).__init__()
        self.in_features = in_features
        self.out_features = out_features
        self.s = s
        self.m = m
        self.weight = nn.Parameter(torch.Tensor(out_features, in_features))
        nn.init.xavier_uniform_(self.weight)

    def forward(self, embeddings, label):
        # Cosine(theta) & phi(theta)
        cosine = F.linear(F.normalize(embeddings), F.normalize(self.weight))
        one_hot = F.one_hot(label.long(), num_classes=self.out_features).float()

        # Compute the margin with cosine adjustment
        output = self.s * (cosine - one_hot * self.m)
        return output

    def __repr__(self):
        return f"{self.__class__.__name__}(in_features={self.in_features}, out_features={self.out_features}, s={self.s}, m={self.m})"


# modified from https://github.com/MuggleWang/CosFace_pytorch/blob/master/layer.py
